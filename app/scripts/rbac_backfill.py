"""
Phase 0 RBAC v2 Idempotent CSV Backfill CLI.

Usage:
    python -m app.scripts.rbac_backfill --csv ./data/rbac_audit_reviewed.csv --dry-run
    python -m app.scripts.rbac_backfill --csv ./data/rbac_audit_reviewed.csv --apply --actor-username admin

Validates all rows fail-fast BEFORE any DB write:
- Required CSV columns present & no duplicate user_ids
- Active role exists in `roles` (rejects inactive CLUSTER_MANAGER / MARKETING_OPS)
- Valid store_scope in {"ALL_STORES", "SELECTED_STORES", "UNASSIGNED"} and in role.allowed_scopes
- ALL_STORES / UNASSIGNED -> empty suggested_store_codes
- SELECTED_STORES -> >= 1 valid Store.code and <= Settings.RBAC_MAX_STORES_PER_USER
- Resulting state preserves >= 1 active, non-disabled SUPER_ADMIN account

On `--apply`:
- Acquires pg_advisory_lock(20261221, db=session, blocking=True)
- Updates `users`, replaces `user_stores` idempotently (is_primary=True on first store),
  dual-writes legacy `role` & `is_superuser` (True ONLY for SUPER_ADMIN), bumps `authz_version`
  only when changed, and inserts `RbacAuditLog(action="PHASE0_CSV_BACKFILL")`.
"""

from __future__ import annotations

import argparse
import asyncio
import csv
import json
import sys
from dataclasses import dataclass
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Dict, List, Optional, Sequence, Set, Tuple

from sqlalchemy import delete, select
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker, create_async_engine
from sqlalchemy.orm import selectinload
from sqlalchemy.pool import StaticPool

from app.core.config import get_settings
from app.core.database import pg_advisory_lock
from app.core.rbac import ROLE_PRESET_MAP
from app.models.rbac import RbacAuditLog, Role, UserStore
from app.models.store import Store
from app.models.user import User

RBAC_BACKFILL_LOCK_KEY = 20261221
VALID_STORE_SCOPES = frozenset({"ALL_STORES", "SELECTED_STORES", "UNASSIGNED"})
VALID_AUTH_SOURCES = frozenset({"POPPIES_SYNCED", "LOCAL"})

REQUIRED_CSV_COLUMNS: Tuple[str, ...] = (
    "user_id",
    "username",
    "inferred_auth_source",
    "suggested_role_code",
    "suggested_store_scope",
    "suggested_store_codes",
    "needs_scope_review",
    "assignment_note",
)


@dataclass(frozen=True)
class _ValidatedRow:
    row_number: int
    user: User
    role: Role
    legacy_role: str
    is_superuser: bool
    store_scope: str
    resolved_stores: Tuple[Store, ...]
    auth_source: str
    needs_scope_review: bool
    assignment_note: Optional[str]


def _parse_bool(raw: Any, field_name: str, row_num: int) -> bool:
    if isinstance(raw, bool):
        return raw
    val = str(raw if raw is not None else "").strip().lower()
    if val in ("true", "1", "yes", "y"):
        return True
    if val in ("false", "0", "no", "n", ""):
        return False
    raise ValueError(f"Row {row_num}: invalid boolean '{raw}' for column '{field_name}'.")


def _parse_store_codes(raw: Any) -> List[str]:
    text_val = str(raw or "").strip()
    if not text_val:
        return []
    parts = [p.strip() for part in text_val.split(";") for p in part.split(",")]
    seen: Set[str] = set()
    ordered: List[str] = []
    for code in parts:
        if code and code not in seen:
            seen.add(code)
            ordered.append(code)
    return ordered


def _snapshot_user_state(user: User, store_codes: Sequence[str]) -> Dict[str, Any]:
    return {
        "role": user.role,
        "role_id": user.role_id,
        "is_superuser": bool(user.is_superuser),
        "store_id": user.store_id,
        "store_scope": getattr(user, "store_scope", "UNASSIGNED"),
        "store_codes": list(store_codes),
        "auth_source": getattr(user, "auth_source", "LOCAL"),
        "needs_scope_review": bool(getattr(user, "needs_scope_review", False)),
        "assignment_note": getattr(user, "assignment_note", None),
        "authz_version": int(getattr(user, "authz_version", 1) or 1),
    }


def _read_csv_rows(csv_path: str | Path) -> List[Dict[str, str]]:
    path = Path(csv_path)
    if not path.is_file():
        raise FileNotFoundError(f"CSV file not found: {path}")

    with path.open("r", encoding="utf-8-sig", newline="") as fh:
        reader = csv.DictReader(fh)
        if not reader.fieldnames:
            raise ValueError("CSV file is empty or missing header row.")
        fieldnames = [f.strip() for f in reader.fieldnames if f is not None]
        missing_cols = [c for c in REQUIRED_CSV_COLUMNS if c not in fieldnames]
        if missing_cols:
            raise ValueError(
                f"CSV missing required columns: {', '.join(missing_cols)}"
            )
        rows: List[Dict[str, str]] = []
        for raw_row in reader:
            cleaned = {
                (k.strip() if k is not None else ""): (v.strip() if isinstance(v, str) else "")
                for k, v in raw_row.items()
            }
            rows.append(cleaned)
    return rows


async def _validate_backfill_plan(
    db: AsyncSession,
    csv_rows: List[Dict[str, str]],
) -> Tuple[List[_ValidatedRow], int]:
    if not csv_rows:
        raise ValueError("CSV contains 0 data rows.")

    max_stores = int(getattr(get_settings(), "RBAC_MAX_STORES_PER_USER", 1) or 1)

    roles = (await db.execute(select(Role))).scalars().all()
    if not roles:
        raise ValueError("No roles found in `roles` table; run Alembic/RBAC seed first.")
    roles_by_code: Dict[str, Role] = {r.code: r for r in roles}
    roles_by_id: Dict[str, Role] = {r.id: r for r in roles}

    stores = (await db.execute(select(Store))).scalars().all()
    stores_by_code: Dict[str, Store] = {str(s.code).strip(): s for s in stores if s.code}

    all_users = (
        await db.execute(
            select(User)
            .options(selectinload(User.assigned_stores).selectinload(UserStore.store))
            .order_by(User.id.asc())
            .execution_options(populate_existing=True)
        )
    ).scalars().all()
    users_by_id: Dict[str, User] = {str(u.id): u for u in all_users}

    seen_user_ids: Set[str] = set()
    validated: List[_ValidatedRow] = []
    errors: List[str] = []

    for idx, row in enumerate(csv_rows, start=2):
        user_id = row.get("user_id", "").strip()
        if not user_id:
            errors.append(f"Row {idx}: missing user_id.")
            continue
        if user_id in seen_user_ids:
            errors.append(f"Row {idx}: duplicate user_id '{user_id}'.")
            continue
        seen_user_ids.add(user_id)

        user = users_by_id.get(user_id)
        if user is None:
            errors.append(f"Row {idx}: user_id '{user_id}' not found in users table.")
            continue

        csv_username = row.get("username", "").strip()
        if csv_username and csv_username != user.username:
            errors.append(
                f"Row {idx}: username mismatch for user_id '{user_id}' "
                f"(CSV='{csv_username}', DB='{user.username}')."
            )
            continue

        role_code = row.get("suggested_role_code", "").strip()
        role = roles_by_code.get(role_code)
        if role is None:
            errors.append(f"Row {idx} ({user.username}): unknown role '{role_code}'.")
            continue
        if not bool(role.is_active):
            errors.append(
                f"Row {idx} ({user.username}): role '{role_code}' is inactive in Phase 1-3A."
            )
            continue

        store_scope = row.get("suggested_store_scope", "").strip()
        if store_scope not in VALID_STORE_SCOPES:
            errors.append(
                f"Row {idx} ({user.username}): invalid store_scope '{store_scope}'."
            )
            continue

        allowed_scopes = list(role.allowed_scopes or [])
        if store_scope not in allowed_scopes:
            errors.append(
                f"Row {idx} ({user.username}): store_scope '{store_scope}' is not allowed "
                f"for role '{role_code}' (allowed={allowed_scopes})."
            )
            continue

        store_codes = _parse_store_codes(row.get("suggested_store_codes", ""))
        resolved_stores: List[Store] = []

        if store_scope in ("ALL_STORES", "UNASSIGNED"):
            if store_codes:
                errors.append(
                    f"Row {idx} ({user.username}): store_scope '{store_scope}' requires empty "
                    f"suggested_store_codes, got {store_codes}."
                )
                continue
        else:  # SELECTED_STORES
            if not store_codes:
                errors.append(
                    f"Row {idx} ({user.username}): SELECTED_STORES requires at least 1 store code."
                )
                continue
            if len(store_codes) > max_stores:
                errors.append(
                    f"Row {idx} ({user.username}): {len(store_codes)} stores exceeds "
                    f"RBAC_MAX_STORES_PER_USER={max_stores}."
                )
                continue
            missing_stores = [c for c in store_codes if c not in stores_by_code]
            if missing_stores:
                errors.append(
                    f"Row {idx} ({user.username}): unknown store codes {missing_stores}."
                )
                continue
            resolved_stores = [stores_by_code[c] for c in store_codes]

        auth_source = row.get("inferred_auth_source", "").strip()
        if auth_source not in VALID_AUTH_SOURCES:
            errors.append(
                f"Row {idx} ({user.username}): invalid auth_source '{auth_source}'."
            )
            continue

        try:
            needs_scope_review = _parse_bool(
                row.get("needs_scope_review", "false"), "needs_scope_review", idx
            )
        except ValueError as exc:
            errors.append(str(exc))
            continue

        raw_note = row.get("assignment_note", "").strip()
        if len(raw_note) > 255:
            errors.append(
                f"Row {idx} ({user.username}): assignment_note exceeds 255 characters."
            )
            continue
        assignment_note = raw_note or None

        preset = ROLE_PRESET_MAP.get(role.code)
        legacy_role = preset.legacy_role if preset else user.role
        is_superuser = role.code == "SUPER_ADMIN"

        validated.append(
            _ValidatedRow(
                row_number=idx,
                user=user,
                role=role,
                legacy_role=legacy_role,
                is_superuser=is_superuser,
                store_scope=store_scope,
                resolved_stores=tuple(resolved_stores),
                auth_source=auth_source,
                needs_scope_review=needs_scope_review,
                assignment_note=assignment_note,
            )
        )

    if errors:
        raise ValueError("Phase 0 backfill validation failed:\n- " + "\n- ".join(errors))

    # Last-SUPER_ADMIN protection across resulting DB state
    planned_role_by_uid: Dict[str, str] = {item.user.id: item.role.code for item in validated}
    resulting_super_admins = 0
    for u in all_users:
        if not bool(u.is_active) or bool(getattr(u, "portal_disabled", False)):
            continue
        if u.id in planned_role_by_uid:
            eff_role_code = planned_role_by_uid[u.id]
        else:
            existing_role = roles_by_id.get(u.role_id) if u.role_id else None
            if existing_role is not None:
                eff_role_code = existing_role.code
            elif bool(u.is_superuser) or u.role == "SUPER_ADMIN":
                eff_role_code = "SUPER_ADMIN"
            else:
                eff_role_code = str(u.role or "")
        if eff_role_code == "SUPER_ADMIN":
            resulting_super_admins += 1

    if resulting_super_admins < 1:
        raise ValueError(
            "Phase 0 backfill refused: resulting state would leave 0 active, "
            "non-disabled SUPER_ADMIN accounts."
        )

    return validated, resulting_super_admins


def _row_needs_update(item: _ValidatedRow) -> Tuple[bool, List[str], List[Tuple[str, bool]]]:
    user = item.user
    current_assigned = sorted(
        list(getattr(user, "assigned_stores", None) or []),
        key=lambda us: (not bool(us.is_primary), str(us.store_id)),
    )
    current_store_codes = [
        us.store.code
        for us in current_assigned
        if getattr(us, "store", None) is not None and getattr(us.store, "code", None)
    ]
    current_pairs = [(str(us.store_id), bool(us.is_primary)) for us in current_assigned]
    target_pairs = [(str(s.id), idx == 0) for idx, s in enumerate(item.resolved_stores)]
    target_store_id = str(item.resolved_stores[0].id) if item.resolved_stores else None

    changed = any(
        [
            user.role_id != item.role.id,
            user.role != item.legacy_role,
            bool(user.is_superuser) != item.is_superuser,
            user.store_id != target_store_id,
            getattr(user, "store_scope", "UNASSIGNED") != item.store_scope,
            getattr(user, "auth_source", "LOCAL") != item.auth_source,
            bool(getattr(user, "needs_scope_review", False)) != item.needs_scope_review,
            (getattr(user, "assignment_note", None) or None) != item.assignment_note,
            current_pairs != target_pairs,
        ]
    )
    return changed, current_store_codes, target_pairs


async def run_rbac_backfill(
    db: AsyncSession,
    csv_path: str | Path,
    *,
    apply: bool = False,
    actor_username: Optional[str] = None,
) -> Dict[str, Any]:
    """
    Validate and (when `apply=True`) idempotently apply Phase 0 CSV RBAC backfill.

    `apply=False` performs zero DB writes.
    """
    csv_rows = _read_csv_rows(csv_path)

    async def _execute_backfill() -> Dict[str, Any]:
        validated, super_admin_count = await _validate_backfill_plan(db, csv_rows)

        actor_user_id: Optional[str] = None
        effective_actor_username = (actor_username or "").strip()[:100] or "PHASE0_CSV_BACKFILL"
        if actor_username:
            actor = (
                await db.execute(select(User).where(User.username == actor_username.strip()))
            ).scalar_one_or_none()
            if actor is not None:
                actor_user_id = actor.id
                effective_actor_username = actor.username[:100]

        updated_count = 0
        skipped_unchanged_count = 0
        actions_preview: List[Dict[str, Any]] = []
        now_utc = datetime.now(timezone.utc)

        try:
            for item in validated:
                user = item.user
                needs_update, current_store_codes, target_pairs = _row_needs_update(item)
                target_store_codes = [str(s.code) for s in item.resolved_stores]

                if not needs_update:
                    skipped_unchanged_count += 1
                    if len(actions_preview) < 100:
                        actions_preview.append(
                            {
                                "username": user.username,
                                "action": "SKIPPED_UNCHANGED",
                                "role_code": item.role.code,
                                "store_scope": item.store_scope,
                                "store_codes": target_store_codes,
                            }
                        )
                    continue

                before_snapshot = _snapshot_user_state(user, current_store_codes)
                target_store_id = str(item.resolved_stores[0].id) if item.resolved_stores else None

                if apply:
                    user.role_id = item.role.id
                    user.role = item.legacy_role
                    user.is_superuser = item.is_superuser
                    user.store_id = target_store_id
                    user.store_scope = item.store_scope
                    user.auth_source = item.auth_source
                    user.needs_scope_review = item.needs_scope_review
                    user.assignment_note = item.assignment_note
                    user.authz_version = int(getattr(user, "authz_version", 1) or 1) + 1

                    await db.execute(delete(UserStore).where(UserStore.user_id == user.id))
                    await db.flush()
                    db.expire(user, ["assigned_stores"])

                    for store_id, is_primary in target_pairs:
                        db.add(
                            UserStore(
                                user_id=user.id,
                                store_id=store_id,
                                is_primary=is_primary,
                                created_at=now_utc,
                                created_by=actor_user_id,
                            )
                        )

                    after_snapshot = _snapshot_user_state(user, target_store_codes)
                    db.add(
                        RbacAuditLog(
                            actor_user_id=actor_user_id,
                            actor_username=effective_actor_username,
                            target_type="USER",
                            target_id=user.id,
                            target_label=user.username[:120],
                            action="PHASE0_CSV_BACKFILL",
                            before_json=before_snapshot,
                            after_json=after_snapshot,
                            reason="Phase 0 CSV RBAC v2 backfill",
                            created_at=now_utc,
                        )
                    )

                updated_count += 1
                if len(actions_preview) < 100:
                    actions_preview.append(
                        {
                            "username": user.username,
                            "action": "UPDATED" if apply else "WOULD_UPDATE",
                            "role_code": item.role.code,
                            "store_scope": item.store_scope,
                            "store_codes": target_store_codes,
                        }
                    )

            if apply:
                await db.commit()
        except Exception:
            if apply:
                await db.rollback()
            raise

        return {
            "dry_run": not apply,
            "applied": apply,
            "csv_path": str(csv_path),
            "total_rows": len(validated),
            "updated": updated_count,
            "skipped_unchanged": skipped_unchanged_count,
            "super_admin_active_count": super_admin_count,
            "actions": actions_preview,
        }

    if apply:
        async with pg_advisory_lock(RBAC_BACKFILL_LOCK_KEY, db=db, blocking=True) as acquired:
            if not acquired:
                raise RuntimeError("Failed to acquire RBAC_BACKFILL_LOCK_KEY advisory lock.")
            return await _execute_backfill()

    return await _execute_backfill()


def _create_cli_engine(db_url: str):
    if db_url.startswith("sqlite"):
        return create_async_engine(
            db_url,
            echo=False,
            connect_args={"check_same_thread": False},
            poolclass=StaticPool,
        )
    return create_async_engine(db_url, echo=False, pool_pre_ping=True)


async def _run_cli(
    csv_path: str,
    *,
    apply: bool,
    actor_username: Optional[str],
    db_url: Optional[str],
) -> Dict[str, Any]:
    effective_url = (db_url or get_settings().DATABASE_URL or "").strip()
    if not effective_url:
        raise ValueError("DATABASE_URL is empty; configure .env or pass --db-url.")

    engine = _create_cli_engine(effective_url)
    factory = async_sessionmaker(engine, class_=AsyncSession, expire_on_commit=False)
    try:
        async with factory() as session:
            import app.models  # noqa: F401

            return await run_rbac_backfill(
                session,
                csv_path=csv_path,
                apply=apply,
                actor_username=actor_username,
            )
    finally:
        await engine.dispose()


def build_arg_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        description="Phase 0 RBAC v2 Idempotent CSV Backfill"
    )
    parser.add_argument(
        "--csv",
        required=True,
        help="Path to reviewed RBAC audit CSV",
    )
    mode_group = parser.add_mutually_exclusive_group()
    mode_group.add_argument(
        "--dry-run",
        action="store_true",
        help="Validate and preview changes without writing to DB (default)",
    )
    mode_group.add_argument(
        "--apply",
        action="store_true",
        help="Apply validated changes to DB atomically",
    )
    parser.add_argument(
        "--actor-username",
        default=None,
        help="Optional admin username recorded in rbac_audit_logs",
    )
    parser.add_argument(
        "--db-url",
        default=None,
        help="Optional local database URL override (defaults to Settings.DATABASE_URL)",
    )
    return parser


def main(argv: Optional[Sequence[str]] = None) -> int:
    parser = build_arg_parser()
    args = parser.parse_args(argv)
    apply_mode = bool(args.apply)
    try:
        summary = asyncio.run(
            _run_cli(
                args.csv,
                apply=apply_mode,
                actor_username=args.actor_username,
                db_url=args.db_url,
            )
        )
    except Exception as exc:
        print(json.dumps({"success": False, "error": str(exc)}, ensure_ascii=False), file=sys.stderr)
        return 1
    print(json.dumps({"success": True, **summary}, ensure_ascii=False, indent=2))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
