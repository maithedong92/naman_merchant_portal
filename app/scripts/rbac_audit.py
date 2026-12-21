"""
Phase 0 RBAC v2 Read-Only User & Scope Audit CLI.

Usage:
    python -m app.scripts.rbac_audit --out ./data/rbac_audit.csv

Strictly read-only: performs SELECT queries over `users`, `stores`, `roles`,
and `user_stores`, infers target RBAC v2 role/scope/auth_source mappings, and
writes a reviewable CSV without modifying the database or exposing secrets.
"""

from __future__ import annotations

import argparse
import asyncio
import csv
import json
import re
import sys
from pathlib import Path
from typing import Any, Dict, List, Optional, Sequence, Tuple

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker, create_async_engine
from sqlalchemy.orm import selectinload
from sqlalchemy.pool import StaticPool

from app.core.config import get_settings
from app.core.rbac import ROLE_PRESET_MAP
from app.models.rbac import UserStore
from app.models.user import User

DEFAULT_AUDIT_OUT_PATH = "./data/rbac_audit.csv"

AUDIT_CSV_COLUMNS: Tuple[str, ...] = (
    "user_id",
    "username",
    "full_name",
    "email",
    "is_active",
    "portal_disabled",
    "is_superuser",
    "legacy_role",
    "legacy_store_id",
    "legacy_store_code",
    "inferred_auth_source",
    "suggested_role_code",
    "suggested_store_scope",
    "suggested_store_codes",
    "needs_scope_review",
    "assignment_note",
)

_SEEDED_LOCAL_USERNAMES = {"admin", "superadmin"}
_SEEDED_BRANCH_USERNAME_RE = re.compile(r"^(manager|staff)_[a-z0-9_-]+$", re.IGNORECASE)
_POPPIES_EMAIL_DOMAINS = ("@poppies.namanmarket.local", "@namanmarket.com.vn")


def infer_auth_source(user: User) -> str:
    """Deterministically infer whether an account is POPPIES_SYNCED or LOCAL."""
    existing_auth_source = str(getattr(user, "auth_source", "") or "").strip().upper()
    if existing_auth_source == "POPPIES_SYNCED":
        return "POPPIES_SYNCED"

    user_id = str(getattr(user, "id", "") or "").strip()
    username = str(getattr(user, "username", "") or "").strip().lower()
    email = str(getattr(user, "email", "") or "").strip().lower()

    if user_id.startswith("poppies-"):
        return "POPPIES_SYNCED"

    if any(email.endswith(domain) for domain in _POPPIES_EMAIL_DOMAINS):
        return "POPPIES_SYNCED"

    if email.endswith("@namanmarket.com"):
        if (
            username in _SEEDED_LOCAL_USERNAMES
            or _SEEDED_BRANCH_USERNAME_RE.match(username)
            or username.startswith("local_")
        ):
            return "LOCAL"
        return "POPPIES_SYNCED"

    return "LOCAL"


def infer_rbac_v2_assignment(
    user: User,
    legacy_store_code: Optional[str],
) -> Tuple[str, str, str, bool, str]:
    """
    Apply deterministic Phase 0 inference rules (SPEC.md §4.1).

    Returns:
        (suggested_role_code, suggested_store_scope, suggested_store_codes,
         needs_scope_review, assignment_note)
    """
    legacy_role = str(getattr(user, "role", "") or "").strip()
    is_superuser = bool(getattr(user, "is_superuser", False))
    legacy_store_id = getattr(user, "store_id", None)
    store_code = str(legacy_store_code or "").strip()

    if is_superuser or legacy_role == "SUPER_ADMIN":
        return ("SUPER_ADMIN", "ALL_STORES", "", False, "")

    if legacy_role == "HQ_AUDITOR":
        return (
            "FINANCE_AUDITOR",
            "ALL_STORES",
            "",
            True,
            "Legacy HQ_AUDITOR: xac nhan FINANCE_AUDITOR hay HEAD_OFFICE_MANAGER",
        )

    if legacy_role == "READ_ONLY":
        return (
            "FINANCE_AUDITOR",
            "ALL_STORES",
            "",
            True,
            "Legacy READ_ONLY da khai tu -> FINANCE_AUDITOR; kiem tra lai pham vi",
        )

    if legacy_role == "CS":
        return ("CS_DISPATCHER", "ALL_STORES", "", False, "")

    if legacy_role == "STORE_MANAGER":
        if legacy_store_id is None:
            return (
                "HEAD_OFFICE_MANAGER",
                "ALL_STORES",
                "",
                True,
                "Legacy STORE_MANAGER khong co store_id: xac nhan HEAD_OFFICE_MANAGER hay gan chi nhanh",
            )
        if store_code:
            return ("STORE_MANAGER", "SELECTED_STORES", store_code, False, "")
        return (
            "STORE_MANAGER",
            "UNASSIGNED",
            "",
            True,
            "Legacy STORE_MANAGER co store_id nhung khong tim thay store_code hop le",
        )

    if legacy_role == "STAFF":
        if legacy_store_id is None:
            return (
                "STORE_STAFF",
                "UNASSIGNED",
                "",
                True,
                "STAFF chua gan chi nhanh: can gan chi nhanh truoc khi van hanh",
            )
        if store_code:
            return ("STORE_STAFF", "SELECTED_STORES", store_code, False, "")
        return (
            "STORE_STAFF",
            "UNASSIGNED",
            "",
            True,
            "Legacy STAFF co store_id nhung khong tim thay store_code hop le",
        )

    # Fallback if legacy_role already holds a v2 role code or unexpected value
    if legacy_role in ROLE_PRESET_MAP:
        preset = ROLE_PRESET_MAP[legacy_role]
        if "ALL_STORES" in preset.allowed_scopes and legacy_store_id is None:
            return (legacy_role, "ALL_STORES", "", True, f"Kiem tra lai vai tro {legacy_role}")
        if store_code and "SELECTED_STORES" in preset.allowed_scopes:
            return (legacy_role, "SELECTED_STORES", store_code, True, f"Kiem tra lai vai tro {legacy_role}")
        return (legacy_role, "UNASSIGNED", "", True, f"Kiem tra lai vai tro va pham vi {legacy_role}")

    return (
        "STORE_STAFF",
        "UNASSIGNED",
        "",
        True,
        f"Legacy role khong xac dinh ({legacy_role or 'EMPTY'}): can xac nhan thu cong",
    )


def _format_bool(val: Any) -> str:
    return "true" if bool(val) else "false"


async def run_rbac_audit(
    db: AsyncSession,
    out_path: str | Path = DEFAULT_AUDIT_OUT_PATH,
) -> Dict[str, Any]:
    """
    Execute read-only audit over `users` (left-joined with `stores`, `roles`,
    and `user_stores`), write deterministic CSV, and return summary counts.
    """
    stmt = (
        select(User)
        .options(
            selectinload(User.store),
            selectinload(User.rbac_role),
            selectinload(User.assigned_stores).selectinload(UserStore.store),
        )
        .order_by(User.username.asc(), User.id.asc())
        .execution_options(populate_existing=True)
    )
    users: Sequence[User] = (await db.execute(stmt)).scalars().all()

    rows: List[Dict[str, str]] = []
    by_role: Dict[str, int] = {}
    by_scope: Dict[str, int] = {}
    by_auth_source: Dict[str, int] = {}
    needs_review_count = 0
    unassigned_count = 0
    super_admin_count = 0

    for user in users:
        legacy_store_code = user.store.code if getattr(user, "store", None) is not None else ""
        inferred_auth_source = infer_auth_source(user)
        (
            suggested_role_code,
            suggested_store_scope,
            suggested_store_codes,
            needs_scope_review,
            assignment_note,
        ) = infer_rbac_v2_assignment(user, legacy_store_code)

        # Preserve existing active user_stores only when legacy store_id was null
        # for branch roles that already had Phase 1 assignments in DB.
        if (
            not suggested_store_codes
            and suggested_role_code in ("STORE_MANAGER", "STORE_STAFF")
            and getattr(user, "assigned_stores", None)
        ):
            ordered_us = sorted(
                user.assigned_stores,
                key=lambda us: (not bool(us.is_primary), str(us.store_id)),
            )
            codes = [
                us.store.code
                for us in ordered_us
                if getattr(us, "store", None) is not None and getattr(us.store, "code", None)
            ]
            if codes:
                suggested_store_scope = "SELECTED_STORES"
                suggested_store_codes = ",".join(codes)
                needs_scope_review = False
                assignment_note = ""

        row = {
            "user_id": str(user.id),
            "username": str(user.username or ""),
            "full_name": str(user.full_name or ""),
            "email": str(user.email or ""),
            "is_active": _format_bool(user.is_active),
            "portal_disabled": _format_bool(getattr(user, "portal_disabled", False)),
            "is_superuser": _format_bool(user.is_superuser),
            "legacy_role": str(user.role or ""),
            "legacy_store_id": str(user.store_id) if user.store_id is not None else "",
            "legacy_store_code": str(legacy_store_code or ""),
            "inferred_auth_source": inferred_auth_source,
            "suggested_role_code": suggested_role_code,
            "suggested_store_scope": suggested_store_scope,
            "suggested_store_codes": suggested_store_codes,
            "needs_scope_review": _format_bool(needs_scope_review),
            "assignment_note": assignment_note,
        }
        rows.append(row)

        by_role[suggested_role_code] = by_role.get(suggested_role_code, 0) + 1
        by_scope[suggested_store_scope] = by_scope.get(suggested_store_scope, 0) + 1
        by_auth_source[inferred_auth_source] = by_auth_source.get(inferred_auth_source, 0) + 1
        if needs_scope_review:
            needs_review_count += 1
        if suggested_store_scope == "UNASSIGNED":
            unassigned_count += 1
        if suggested_role_code == "SUPER_ADMIN" and bool(user.is_active) and not bool(getattr(user, "portal_disabled", False)):
            super_admin_count += 1

    target = Path(out_path)
    target.parent.mkdir(parents=True, exist_ok=True)
    with target.open("w", encoding="utf-8", newline="") as fh:
        writer = csv.DictWriter(fh, fieldnames=list(AUDIT_CSV_COLUMNS))
        writer.writeheader()
        writer.writerows(rows)

    return {
        "out_path": str(target),
        "total_users": len(rows),
        "super_admin_active_count": super_admin_count,
        "unassigned_count": unassigned_count,
        "needs_scope_review_count": needs_review_count,
        "by_role": by_role,
        "by_scope": by_scope,
        "by_auth_source": by_auth_source,
    }


def _create_cli_engine(db_url: str):
    if db_url.startswith("sqlite"):
        return create_async_engine(
            db_url,
            echo=False,
            connect_args={"check_same_thread": False},
            poolclass=StaticPool,
        )
    return create_async_engine(db_url, echo=False, pool_pre_ping=True)


async def _run_cli(out_path: str, db_url: Optional[str]) -> Dict[str, Any]:
    effective_url = (db_url or get_settings().DATABASE_URL or "").strip()
    if not effective_url:
        raise ValueError("DATABASE_URL is empty; configure .env or pass --db-url.")

    engine = _create_cli_engine(effective_url)
    factory = async_sessionmaker(engine, class_=AsyncSession, expire_on_commit=False)
    try:
        async with factory() as session:
            # Ensure models are registered in SQLAlchemy mapper registry
            import app.models  # noqa: F401

            return await run_rbac_audit(session, out_path=out_path)
    finally:
        await engine.dispose()


def build_arg_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        description="Phase 0 RBAC v2 Read-Only User & Store Scope Audit"
    )
    parser.add_argument(
        "--out",
        default=DEFAULT_AUDIT_OUT_PATH,
        help=f"Output CSV path (default: {DEFAULT_AUDIT_OUT_PATH})",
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
    try:
        summary = asyncio.run(_run_cli(args.out, args.db_url))
    except Exception as exc:
        print(json.dumps({"success": False, "error": str(exc)}, ensure_ascii=False), file=sys.stderr)
        return 1
    print(json.dumps({"success": True, **summary}, ensure_ascii=False, indent=2))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
