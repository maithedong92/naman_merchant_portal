from __future__ import annotations

import csv
import json
from pathlib import Path
from typing import Any, List, Tuple

import pytest
import pytest_asyncio
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker, create_async_engine

from app.core.database import Base
from app.core.rbac import ensure_rbac_seeded
from app.core.security import hash_password
from app.models.rbac import RbacAuditLog, Role, UserStore
from app.models.store import Store
from app.models.user import User, UserRole
from app.scripts import rbac_audit, rbac_backfill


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


async def _seed_sample_users_and_stores(db: AsyncSession) -> Tuple[Store, Store]:
    st1 = Store(id="st-10001", code="10001", name="Nam An Thảo Điền", is_active=True)
    st4 = Store(id="st-10004", code="10004", name="Nam An An Phú", is_active=True)
    db.add_all([st1, st4])
    await db.flush()

    pw_hash = hash_password("TestPass123!")
    users = [
        User(
            id="u-sa",
            username="admin",
            email="admin@namanmarket.com",
            hashed_password=pw_hash,
            full_name="System Admin",
            role=UserRole.SUPER_ADMIN.value,
            store_id=None,
            is_active=True,
            portal_disabled=False,
            is_superuser=True,
        ),
        User(
            id="u-hq-auditor",
            username="auditor.lan",
            email="lan.auditor@namanmarket.com.vn",
            hashed_password=pw_hash,
            full_name="HQ Auditor",
            role=UserRole.HQ_AUDITOR.value,
            store_id=None,
            is_active=True,
            portal_disabled=False,
            is_superuser=False,
        ),
        User(
            id="u-readonly",
            username="readonly_viewer",
            email="viewer@gmail.com",
            hashed_password=pw_hash,
            full_name="Legacy ReadOnly",
            role=UserRole.READ_ONLY.value,
            store_id="st-10001",
            is_active=True,
            portal_disabled=False,
            is_superuser=False,
        ),
        User(
            id="u-cs",
            username="cs.huong",
            email="huong.cs@namanmarket.com",
            hashed_password=pw_hash,
            full_name="CS Dispatcher",
            role=UserRole.CS.value,
            store_id=None,
            is_active=True,
            portal_disabled=False,
            is_superuser=False,
        ),
        User(
            id="u-ho-mgr",
            username="ho.manager",
            email="ho.mgr@poppies.namanmarket.local",
            hashed_password=pw_hash,
            full_name="HO Manager",
            role=UserRole.STORE_MANAGER.value,
            store_id=None,
            is_active=True,
            portal_disabled=False,
            is_superuser=False,
        ),
        User(
            id="u-mgr-10001",
            username="manager_10001",
            email="manager.10001@namanmarket.com",
            hashed_password=pw_hash,
            full_name="Store Manager 10001",
            role=UserRole.STORE_MANAGER.value,
            store_id="st-10001",
            is_active=True,
            portal_disabled=False,
            is_superuser=False,
        ),
        User(
            id="poppies-staff-10004",
            username="staff_10004",
            email="staff.10004@namanmarket.com",
            hashed_password=pw_hash,
            full_name="Store Staff 10004",
            role=UserRole.STAFF.value,
            store_id="st-10004",
            is_active=True,
            portal_disabled=False,
            is_superuser=False,
        ),
        User(
            id="u-staff-unassigned",
            username="nv_moi",
            email="nv.moi@namanmarket.com.vn",
            hashed_password=pw_hash,
            full_name="Unassigned Staff",
            role=UserRole.STAFF.value,
            store_id=None,
            is_active=True,
            portal_disabled=False,
            is_superuser=False,
        ),
    ]
    db.add_all(users)
    await db.commit()
    return st1, st4


def _read_csv(path: Path) -> Tuple[List[str], List[dict]]:
    with path.open("r", encoding="utf-8", newline="") as fh:
        reader = csv.DictReader(fh)
        return list(reader.fieldnames or []), list(reader)


def _write_csv(path: Path, fieldnames: List[str], rows: List[dict]) -> None:
    with path.open("w", encoding="utf-8", newline="") as fh:
        writer = csv.DictWriter(fh, fieldnames=fieldnames)
        writer.writeheader()
        writer.writerows(rows)


@pytest.mark.asyncio
async def test_rbac_audit_readonly_export_and_deterministic_inference(
    db_session: AsyncSession,
    tmp_path: Path,
):
    await _seed_sample_users_and_stores(db_session)
    out_csv = tmp_path / "nested" / "rbac_audit.csv"

    summary = await rbac_audit.run_rbac_audit(db_session, out_path=out_csv)
    assert out_csv.is_file()
    assert summary["total_users"] == 8
    assert summary["super_admin_active_count"] == 1
    assert summary["unassigned_count"] == 1
    assert summary["needs_scope_review_count"] == 4

    raw_text = out_csv.read_text(encoding="utf-8")
    assert "$2b$" not in raw_text
    assert "$2a$" not in raw_text
    assert "hashed_password" not in raw_text

    fieldnames, rows = _read_csv(out_csv)
    assert tuple(fieldnames) == rbac_audit.AUDIT_CSV_COLUMNS

    by_username = {r["username"]: r for r in rows}

    # SUPER_ADMIN
    assert by_username["admin"]["inferred_auth_source"] == "LOCAL"
    assert by_username["admin"]["suggested_role_code"] == "SUPER_ADMIN"
    assert by_username["admin"]["suggested_store_scope"] == "ALL_STORES"
    assert by_username["admin"]["suggested_store_codes"] == ""
    assert by_username["admin"]["needs_scope_review"] == "false"

    # HQ_AUDITOR -> FINANCE_AUDITOR + needs_scope_review
    assert by_username["auditor.lan"]["inferred_auth_source"] == "POPPIES_SYNCED"
    assert by_username["auditor.lan"]["suggested_role_code"] == "FINANCE_AUDITOR"
    assert by_username["auditor.lan"]["suggested_store_scope"] == "ALL_STORES"
    assert by_username["auditor.lan"]["needs_scope_review"] == "true"

    # READ_ONLY -> FINANCE_AUDITOR + needs_scope_review
    assert by_username["readonly_viewer"]["inferred_auth_source"] == "LOCAL"
    assert by_username["readonly_viewer"]["suggested_role_code"] == "FINANCE_AUDITOR"
    assert by_username["readonly_viewer"]["suggested_store_scope"] == "ALL_STORES"
    assert by_username["readonly_viewer"]["suggested_store_codes"] == ""
    assert by_username["readonly_viewer"]["needs_scope_review"] == "true"

    # CS -> CS_DISPATCHER
    assert by_username["cs.huong"]["inferred_auth_source"] == "POPPIES_SYNCED"
    assert by_username["cs.huong"]["suggested_role_code"] == "CS_DISPATCHER"
    assert by_username["cs.huong"]["suggested_store_scope"] == "ALL_STORES"
    assert by_username["cs.huong"]["needs_scope_review"] == "false"

    # STORE_MANAGER(store_id=None) -> HEAD_OFFICE_MANAGER + ALL_STORES + needs_scope_review
    assert by_username["ho.manager"]["inferred_auth_source"] == "POPPIES_SYNCED"
    assert by_username["ho.manager"]["suggested_role_code"] == "HEAD_OFFICE_MANAGER"
    assert by_username["ho.manager"]["suggested_store_scope"] == "ALL_STORES"
    assert by_username["ho.manager"]["needs_scope_review"] == "true"

    # STORE_MANAGER(store_id=st-10001) -> STORE_MANAGER + SELECTED_STORES(10001)
    assert by_username["manager_10001"]["inferred_auth_source"] == "LOCAL"
    assert by_username["manager_10001"]["suggested_role_code"] == "STORE_MANAGER"
    assert by_username["manager_10001"]["suggested_store_scope"] == "SELECTED_STORES"
    assert by_username["manager_10001"]["suggested_store_codes"] == "10001"
    assert by_username["manager_10001"]["needs_scope_review"] == "false"

    # STAFF(id=poppies-*, store_id=st-10004) -> POPPIES_SYNCED + STORE_STAFF + SELECTED_STORES(10004)
    assert by_username["staff_10004"]["inferred_auth_source"] == "POPPIES_SYNCED"
    assert by_username["staff_10004"]["suggested_role_code"] == "STORE_STAFF"
    assert by_username["staff_10004"]["suggested_store_scope"] == "SELECTED_STORES"
    assert by_username["staff_10004"]["suggested_store_codes"] == "10004"
    assert by_username["staff_10004"]["needs_scope_review"] == "false"

    # STAFF(store_id=None) -> STORE_STAFF + UNASSIGNED + needs_scope_review
    assert by_username["nv_moi"]["inferred_auth_source"] == "POPPIES_SYNCED"
    assert by_username["nv_moi"]["suggested_role_code"] == "STORE_STAFF"
    assert by_username["nv_moi"]["suggested_store_scope"] == "UNASSIGNED"
    assert by_username["nv_moi"]["suggested_store_codes"] == ""
    assert by_username["nv_moi"]["needs_scope_review"] == "true"

    # Verify audit was strictly read-only (zero role_id, zero user_stores, zero audit logs)
    users_db = (await db_session.execute(select(User))).scalars().all()
    assert all(u.role_id is None for u in users_db)
    assert (await db_session.execute(select(UserStore))).scalars().all() == []
    assert (await db_session.execute(select(RbacAuditLog))).scalars().all() == []


@pytest.mark.asyncio
async def test_rbac_backfill_dry_run_apply_idempotency_and_audit_log(
    db_session: AsyncSession,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
):
    await _seed_sample_users_and_stores(db_session)
    audit_csv = tmp_path / "audit.csv"
    await rbac_audit.run_rbac_audit(db_session, out_path=audit_csv)

    lock_calls: List[Tuple[int, bool]] = []
    orig_lock = rbac_backfill.pg_advisory_lock

    def _spy_lock(lock_key: int, db: Any = None, **kwargs: Any):
        lock_calls.append((lock_key, bool(kwargs.get("blocking"))))
        return orig_lock(lock_key, db=db, **kwargs)

    monkeypatch.setattr(rbac_backfill, "pg_advisory_lock", _spy_lock)

    # Simulate legacy drift: ho.manager had is_superuser=True in DB prior to backfill;
    # reviewed CSV assigns HEAD_OFFICE_MANAGER, so backfill must force is_superuser=False.
    ho_pre = (await db_session.execute(select(User).where(User.id == "u-ho-mgr"))).scalar_one()
    ho_pre.is_superuser = True
    await db_session.commit()

    # 1. Dry-run: must make zero DB writes and not acquire write lock
    dry_res = await rbac_backfill.run_rbac_backfill(
        db_session, audit_csv, apply=False, actor_username="admin"
    )
    assert dry_res["dry_run"] is True
    assert dry_res["applied"] is False
    assert dry_res["updated"] == 8
    assert dry_res["skipped_unchanged"] == 0
    assert lock_calls == []

    users_db = (await db_session.execute(select(User))).scalars().all()
    assert all(u.role_id is None for u in users_db)
    assert (await db_session.execute(select(UserStore))).scalars().all() == []
    assert (await db_session.execute(select(RbacAuditLog))).scalars().all() == []

    # 2. Apply: acquires lock 20261221 (blocking=True), updates all 8 users, creates UserStores & RbacAuditLogs
    apply_res = await rbac_backfill.run_rbac_backfill(
        db_session, audit_csv, apply=True, actor_username="admin"
    )
    assert apply_res["dry_run"] is False
    assert apply_res["applied"] is True
    assert apply_res["updated"] == 8
    assert apply_res["skipped_unchanged"] == 0
    assert lock_calls == [(20261221, True)]

    roles_by_code = {r.code: r for r in (await db_session.execute(select(Role))).scalars().all()}
    users_by_name = {
        u.username: u
        for u in (
            await db_session.execute(select(User).execution_options(populate_existing=True))
        )
        .scalars()
        .all()
    }

    assert users_by_name["admin"].role_id == roles_by_code["SUPER_ADMIN"].id
    assert users_by_name["admin"].is_superuser is True
    assert users_by_name["admin"].authz_version == 2

    # HEAD_OFFICE_MANAGER dual-write must reset legacy is_superuser=False!
    ho = users_by_name["ho.manager"]
    assert ho.role_id == roles_by_code["HEAD_OFFICE_MANAGER"].id
    assert ho.role == UserRole.STORE_MANAGER.value
    assert ho.is_superuser is False
    assert ho.store_scope == "ALL_STORES"
    assert ho.store_id is None
    assert ho.auth_source == "POPPIES_SYNCED"
    assert ho.needs_scope_review is True
    assert ho.authz_version == 2

    # READ_ONLY retired -> FINANCE_AUDITOR + HQ_AUDITOR legacy_role + store_id cleared
    ro = users_by_name["readonly_viewer"]
    assert ro.role_id == roles_by_code["FINANCE_AUDITOR"].id
    assert ro.role == UserRole.HQ_AUDITOR.value
    assert ro.store_scope == "ALL_STORES"
    assert ro.store_id is None

    # Branch manager & staff have UserStore(is_primary=True)
    mgr = users_by_name["manager_10001"]
    assert mgr.role_id == roles_by_code["STORE_MANAGER"].id
    assert mgr.store_scope == "SELECTED_STORES"
    assert mgr.store_id == "st-10001"
    mgr_stores = (
        await db_session.execute(select(UserStore).where(UserStore.user_id == mgr.id))
    ).scalars().all()
    assert len(mgr_stores) == 1 and mgr_stores[0].store_id == "st-10001" and mgr_stores[0].is_primary is True

    # Audit logs generated for every updated user with no hashed_password leaked
    logs = (await db_session.execute(select(RbacAuditLog))).scalars().all()
    assert len(logs) == 8
    assert all(l.action == "PHASE0_CSV_BACKFILL" and l.target_type == "USER" for l in logs)
    assert all(l.actor_user_id == "u-sa" and l.actor_username == "admin" for l in logs)
    assert all("hashed_password" not in (l.before_json or {}) and "hashed_password" not in (l.after_json or {}) for l in logs)

    # 3. Idempotent re-run on exact same CSV -> 0 updates, 8 skipped_unchanged, authz_version & logs unchanged
    rerun_res = await rbac_backfill.run_rbac_backfill(
        db_session, audit_csv, apply=True, actor_username="admin"
    )
    assert rerun_res["updated"] == 0
    assert rerun_res["skipped_unchanged"] == 8

    users_after_rerun = {
        u.username: u
        for u in (
            await db_session.execute(select(User).execution_options(populate_existing=True))
        )
        .scalars()
        .all()
    }
    assert all(u.authz_version == 2 for u in users_after_rerun.values())
    assert len((await db_session.execute(select(RbacAuditLog))).scalars().all()) == 8
    assert len((await db_session.execute(select(UserStore))).scalars().all()) == 2

    # 4. Modify 1 user's store in CSV (10001 -> 10004) and re-apply -> only 1 updated, UserStore replaced cleanly
    fieldnames, rows = _read_csv(audit_csv)
    for row in rows:
        if row["username"] == "manager_10001":
            row["suggested_store_codes"] = "10004"
    _write_csv(audit_csv, fieldnames, rows)

    mod_res = await rbac_backfill.run_rbac_backfill(
        db_session, audit_csv, apply=True, actor_username="admin"
    )
    assert mod_res["updated"] == 1
    assert mod_res["skipped_unchanged"] == 7

    mgr_stores_after = (
        await db_session.execute(select(UserStore).where(UserStore.user_id == mgr.id))
    ).scalars().all()
    assert len(mgr_stores_after) == 1
    assert mgr_stores_after[0].store_id == "st-10004"
    assert mgr_stores_after[0].is_primary is True


@pytest.mark.asyncio
async def test_rbac_backfill_validation_gate_rejects_invalid_inputs_and_last_superadmin(
    db_session: AsyncSession,
    tmp_path: Path,
):
    await _seed_sample_users_and_stores(db_session)
    base_csv = tmp_path / "base.csv"
    await rbac_audit.run_rbac_audit(db_session, out_path=base_csv)
    fieldnames, base_rows = _read_csv(base_csv)

    async def _assert_rejected(mutated_rows: List[dict], err_substr: str, custom_fields: List[str] | None = None):
        bad_csv = tmp_path / "bad.csv"
        _write_csv(bad_csv, custom_fields or fieldnames, mutated_rows)
        with pytest.raises(ValueError) as exc_info:
            await rbac_backfill.run_rbac_backfill(db_session, bad_csv, apply=True)
        assert err_substr in str(exc_info.value)
        # Ensure zero DB writes happened on fail-fast rejection
        users_db = (await db_session.execute(select(User))).scalars().all()
        assert all(u.role_id is None for u in users_db)
        assert (await db_session.execute(select(RbacAuditLog))).scalars().all() == []

    # 1. Missing required column
    reduced_fields = [f for f in fieldnames if f != "suggested_store_scope"]
    reduced_rows = [{k: v for k, v in r.items() if k != "suggested_store_scope"} for r in base_rows]
    await _assert_rejected(reduced_rows, "missing required columns", custom_fields=reduced_fields)

    # 2. Inactive role (CLUSTER_MANAGER / MARKETING_OPS)
    rows_inactive = [dict(r) for r in base_rows]
    rows_inactive[1]["suggested_role_code"] = "CLUSTER_MANAGER"
    rows_inactive[1]["suggested_store_scope"] = "SELECTED_STORES"
    rows_inactive[1]["suggested_store_codes"] = "10001"
    await _assert_rejected(rows_inactive, "inactive")

    # 3. Incompatible scope for role (FINANCE_AUDITOR with SELECTED_STORES)
    rows_bad_scope = [dict(r) for r in base_rows]
    for r in rows_bad_scope:
        if r["username"] == "auditor.lan":
            r["suggested_store_scope"] = "SELECTED_STORES"
            r["suggested_store_codes"] = "10001"
    await _assert_rejected(rows_bad_scope, "not allowed for role")

    # 4. ALL_STORES with non-empty store codes
    rows_all_with_codes = [dict(r) for r in base_rows]
    for r in rows_all_with_codes:
        if r["username"] == "cs.huong":
            r["suggested_store_codes"] = "10001"
    await _assert_rejected(rows_all_with_codes, "requires empty suggested_store_codes")

    # 5. SELECTED_STORES exceeding RBAC_MAX_STORES_PER_USER=1
    rows_multi_store = [dict(r) for r in base_rows]
    for r in rows_multi_store:
        if r["username"] == "manager_10001":
            r["suggested_store_codes"] = "10001,10004"
    await _assert_rejected(rows_multi_store, "RBAC_MAX_STORES_PER_USER=1")

    # 6. SELECTED_STORES with unknown store code
    rows_unknown_store = [dict(r) for r in base_rows]
    for r in rows_unknown_store:
        if r["username"] == "manager_10001":
            r["suggested_store_codes"] = "99999"
    await _assert_rejected(rows_unknown_store, "unknown store codes")

    # 7. Last-SUPER_ADMIN guard: demoting the only active SUPER_ADMIN -> refused
    rows_no_sa = [dict(r) for r in base_rows]
    for r in rows_no_sa:
        if r["username"] == "admin":
            r["suggested_role_code"] = "HEAD_OFFICE_MANAGER"
            r["suggested_store_scope"] = "ALL_STORES"
    await _assert_rejected(rows_no_sa, "0 active, non-disabled SUPER_ADMIN")


@pytest.mark.asyncio
async def test_phase0_cli_main_roundtrip_sqlite_file(tmp_path: Path):
    db_file = tmp_path / "phase0_cli.db"
    db_url = f"sqlite+aiosqlite:///{db_file.as_posix()}"

    engine = create_async_engine(db_url, echo=False)
    async with engine.begin() as conn:
        await conn.exec_driver_sql("PRAGMA foreign_keys=ON")
        await conn.run_sync(Base.metadata.create_all)
    factory = async_sessionmaker(engine, class_=AsyncSession, expire_on_commit=False)
    async with factory() as session:
        await ensure_rbac_seeded(session)
        await _seed_sample_users_and_stores(session)
    await engine.dispose()

    csv_path = tmp_path / "cli_audit.csv"
    rc_audit = await asyncio_to_thread_cli(
        rbac_audit.main, ["--out", str(csv_path), "--db-url", db_url]
    )
    assert rc_audit == 0
    assert csv_path.is_file()

    rc_dry = await asyncio_to_thread_cli(
        rbac_backfill.main, ["--csv", str(csv_path), "--dry-run", "--db-url", db_url]
    )
    assert rc_dry == 0

    rc_apply = await asyncio_to_thread_cli(
        rbac_backfill.main,
        ["--csv", str(csv_path), "--apply", "--actor-username", "admin", "--db-url", db_url],
    )
    assert rc_apply == 0

    # Verify CLI rejects mutually exclusive --dry-run and --apply
    with pytest.raises(SystemExit) as exc_sys:
        rbac_backfill.main(["--csv", str(csv_path), "--dry-run", "--apply", "--db-url", db_url])
    assert exc_sys.value.code != 0


async def asyncio_to_thread_cli(fn, argv: List[str]) -> int:
    import asyncio

    return await asyncio.to_thread(fn, argv)
