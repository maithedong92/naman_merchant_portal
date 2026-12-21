"""
One-way User & Password Hash Synchronization from Poppies ERP -> NAM_UMP PostgreSQL (`users`).

Implements API Contract `INQ-20261216-0042` + RBAC v2 Phase 1 rules:
- Pulls `GET /api/v1/ump/users` (paginated + `updated_since` watermark with 1-minute overlap)
  and `GET /api/v1/ump/users/{identifier}` via dedicated header `X-UMP-User-Sync-Key`.
- Completes ALL Poppies HTTP pulls BEFORE opening DB write/FOR UPDATE locks.
- Matches STRICTLY by `LOWER(TRIM(username))` (NEVER `employee_code`).
- Preserves existing UMP `role`, `role_id`, `is_superuser`, `store_id`, `store_scope`,
  `user_stores`, `portal_disabled`, and `needs_scope_review` (`PRESERVE_EXISTING_UMP_ROLE_AND_STORE`).
- Overwrites `hashed_password` ONLY when `has_usable_password=True` and hash is valid bcrypt (`$2...`).
- Increments `token_version` & `authz_version` and revokes active `RefreshToken`s (`revoked_at`)
  when password hash changes, `is_active` becomes `False`, or Rehire Quarantine triggers.
- Enforces Q4 Rehire Quarantine (`is_active: False -> True` with `portal_disabled=False` and
  `reconcile_legacy_portal_disabled=False`), with Case A (`SUPER_ADMIN` -> `portal_disabled=True`
  + CRITICAL log + audit) and Case B (non-`SUPER_ADMIN` -> `STORE_STAFF` + `UNASSIGNED` + delete `user_stores`).
- Supports one-time `reconcile_legacy_portal_disabled=True` for legacy `portal_disabled=True` rows.
- Leaves `LOCAL` accounts absent from Poppies untouched.
"""

from __future__ import annotations

from datetime import datetime, timedelta, timezone
import logging
import re
import time
from typing import Any, Dict, List, Optional, Set, Tuple

from sqlalchemy import delete, desc, select
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.config import get_settings
from app.core.database import pg_advisory_lock
from app.core.rbac import ensure_rbac_seeded
from app.models.base import generate_uuid
from app.models.rbac import RbacAuditLog, Role, UserStore
from app.models.store import Store
from app.models.sync_log import SyncLog
from app.models.user import AuditSecurityLog, RefreshToken, User, UserRole
from app.services.poppies_client import PoppiesClient, poppies_client

logger = logging.getLogger("naman_portal.poppies_user_sync")

POPPIES_USER_SYNC_LOCK_KEY = 20261217
POPPIES_USER_SYNC_TYPE = "POPPIES_USER_SYNC"
UNUSABLE_PASSWORD_SENTINEL = "!UNUSABLE_NO_PASSWORD_SET"
WATERMARK_OVERLAP_SECONDS = 60
_BCRYPT_PREFIXES = ("$2a$", "$2b$", "$2y$")
_BASIC_EMAIL_RE = re.compile(r"^[^@\s]+@[^@\s]+\.[^@\s]+$")


def _parse_iso_dt(raw: Any) -> Optional[datetime]:
    if not raw:
        return None
    if isinstance(raw, datetime):
        return raw if raw.tzinfo else raw.replace(tzinfo=timezone.utc)
    if not isinstance(raw, str):
        return None
    text_val = raw.strip()
    if not text_val:
        return None
    try:
        normalized = text_val[:-1] + "+00:00" if text_val.endswith("Z") else text_val
        dt = datetime.fromisoformat(normalized)
        return dt if dt.tzinfo else dt.replace(tzinfo=timezone.utc)
    except ValueError:
        return None


def _is_valid_bcrypt_hash(raw: Any) -> bool:
    if not isinstance(raw, str):
        return False
    val = raw.strip()
    return len(val) >= 59 and val.startswith(_BCRYPT_PREFIXES)


def _normalize_poppies_active(item: Dict[str, Any]) -> bool:
    status_str = str(item.get("status") or "").strip().lower()
    if status_str in ("inactive", "disabled", "deleted", "resigned", "locked"):
        return False
    if bool(item.get("portal_disabled")):
        return False
    raw_active = item.get("is_active")
    if raw_active is None:
        return status_str in ("active", "enabled", "")
    return bool(raw_active)


def _extract_users_from_response(resp: Dict[str, Any]) -> Tuple[List[Dict[str, Any]], Optional[str], bool]:
    """Normalize Poppies list response into `(items, next_updated_since, has_more)`."""
    if not isinstance(resp, dict):
        return [], None, False
    items = (
        resp.get("items")
        or resp.get("users")
        or (resp.get("data", {}).get("items") if isinstance(resp.get("data"), dict) else None)
        or (resp.get("data") if isinstance(resp.get("data"), list) else None)
        or []
    )
    items = [it for it in items if isinstance(it, dict)]
    next_wm = (
        resp.get("next_updated_since")
        or (resp.get("data", {}).get("next_updated_since") if isinstance(resp.get("data"), dict) else None)
        or (resp.get("meta", {}).get("next_updated_since") if isinstance(resp.get("meta"), dict) else None)
    )
    has_more_raw = resp.get("has_more")
    if has_more_raw is None and isinstance(resp.get("pagination"), dict):
        has_more_raw = resp["pagination"].get("has_more")
    if has_more_raw is None and isinstance(resp.get("meta"), dict):
        has_more_raw = resp["meta"].get("has_more")
    return items, (str(next_wm).strip() if next_wm else None), bool(has_more_raw)


def _snapshot_user_rbac_state(user: User) -> Dict[str, Any]:
    return {
        "role": user.role,
        "role_id": user.role_id,
        "store_id": user.store_id,
        "store_scope": getattr(user, "store_scope", "UNASSIGNED"),
        "is_active": bool(user.is_active),
        "portal_disabled": bool(getattr(user, "portal_disabled", False)),
        "is_superuser": bool(user.is_superuser),
        "needs_scope_review": bool(getattr(user, "needs_scope_review", False)),
        "auth_source": getattr(user, "auth_source", "LOCAL"),
        "authz_version": int(getattr(user, "authz_version", 1) or 1),
    }


class PoppiesUserSyncService:
    """Service pulling user accounts & bcrypt password hashes one-way from Poppies ERP."""

    def __init__(self, client: Optional[PoppiesClient] = None) -> None:
        self.client: PoppiesClient = client or poppies_client
        self.last_sync_at: Optional[datetime] = None
        self.last_error: Optional[str] = None
        self.last_summary: Optional[Dict[str, Any]] = None

    async def get_last_watermark(self, db: AsyncSession) -> Tuple[Optional[str], Optional[datetime]]:
        """Read latest successful `next_updated_since` watermark from `sync_logs`."""
        log = (
            await db.execute(
                select(SyncLog)
                .where(
                    SyncLog.channel_code == "POPPIES",
                    SyncLog.sync_type == POPPIES_USER_SYNC_TYPE,
                    SyncLog.status == "SUCCESS",
                )
                .order_by(desc(SyncLog.created_at))
                .limit(1)
            )
        ).scalar_one_or_none()
        if log is None or not isinstance(log.response_payload, dict):
            return None, None
        wm = log.response_payload.get("next_updated_since")
        return (str(wm).strip() if wm else None), log.created_at

    async def get_status(self, db: AsyncSession) -> Dict[str, Any]:
        cfg = get_settings()
        wm, last_log_at = await self.get_last_watermark(db)
        return {
            "enabled": bool(getattr(cfg, "POPPIES_USER_SYNC_ENABLED", True)),
            "is_configured": self.client.is_user_sync_configured,
            "interval_seconds": int(getattr(cfg, "POPPIES_USER_SYNC_INTERVAL_SECONDS", 900) or 900),
            "last_watermark": wm,
            "last_sync_at": (
                (self.last_sync_at or last_log_at).isoformat()
                if (self.last_sync_at or last_log_at)
                else None
            ),
            "last_error": self.last_error,
            "last_summary": self.last_summary,
        }

    @staticmethod
    def _build_unique_email(
        raw_email: Any,
        username: str,
        used_emails_lower: Set[str],
        current_email_lower: Optional[str] = None,
    ) -> str:
        candidate = str(raw_email or "").strip()[:100]
        if candidate and _BASIC_EMAIL_RE.match(candidate):
            low = candidate.lower()
            if low == current_email_lower or low not in used_emails_lower:
                used_emails_lower.add(low)
                return candidate

        if current_email_lower:
            return current_email_lower

        slug = re.sub(r"[^a-z0-9._-]+", "_", username.strip().lower()).strip("_") or "user"
        base = f"{slug[:60]}@poppies.namanmarket.local"
        if base.lower() not in used_emails_lower:
            used_emails_lower.add(base.lower())
            return base
        idx = 2
        while True:
            alt = f"{slug[:55]}_{idx}@poppies.namanmarket.local"
            if alt.lower() not in used_emails_lower:
                used_emails_lower.add(alt.lower())
                return alt
            idx += 1

    @staticmethod
    async def _revoke_user_refresh_tokens(db: AsyncSession, user_id: str, now_utc: datetime) -> None:
        rows = (
            await db.execute(
                select(RefreshToken).where(
                    RefreshToken.user_id == user_id,
                    RefreshToken.revoked_at.is_(None),
                )
            )
        ).scalars().all()
        for tok in rows:
            tok.revoked_at = now_utc

    async def _fetch_poppies_users(
        self,
        *,
        clean_target_user: Optional[str],
        effective_since: Optional[str],
    ) -> Tuple[List[Dict[str, Any]], Optional[str]]:
        fetched_items: List[Dict[str, Any]] = []
        next_watermark: Optional[str] = None

        if clean_target_user:
            single = await self.client.get_ump_user_by_identifier(clean_target_user)
            if single is not None:
                fetched_items = [single]
            return fetched_items, next_watermark

        offset = 0
        page_limit = 200
        for _page in range(25):
            resp = await self.client.get_ump_users(
                status="all",
                updated_since=effective_since,
                include_unusable_passwords=True,
                limit=page_limit,
                offset=offset,
            )
            page_items, page_wm, has_more = _extract_users_from_response(resp)
            if page_wm:
                next_watermark = page_wm
            fetched_items.extend(page_items)
            if not page_items or (not has_more and len(page_items) < page_limit):
                break
            offset += len(page_items)

        return fetched_items, next_watermark

    async def sync_users(
        self,
        db: AsyncSession,
        *,
        full_sync: bool = False,
        dry_run: bool = False,
        username: Optional[str] = None,
        include_inactive_new: bool = False,
        reconcile_legacy_portal_disabled: bool = False,
        triggered_by: str = "SCHEDULER",
    ) -> Dict[str, Any]:
        """Pull users from Poppies ERP and upsert into UMP `users` preserving local RBAC/stores."""
        started = time.monotonic()
        if not self.client.is_user_sync_configured:
            return {
                "success": False,
                "skipped": True,
                "reason": "UMP_USER_SYNC_API_KEY chưa được cấu hình.",
            }

        async with pg_advisory_lock(POPPIES_USER_SYNC_LOCK_KEY, db) as acquired:
            if not acquired:
                return {"success": True, "skipped": True, "reason": "advisory_lock_busy"}

            now_utc = datetime.now(timezone.utc)
            clean_target_user = str(username or "").strip() or None
            effective_since: Optional[str] = None

            if not clean_target_user and not full_sync:
                prev_wm, _ = await self.get_last_watermark(db)
                if prev_wm:
                    parsed_wm = _parse_iso_dt(prev_wm)
                    if parsed_wm is not None:
                        effective_since = (
                            parsed_wm - timedelta(seconds=WATERMARK_OVERLAP_SECONDS)
                        ).isoformat()
                    else:
                        effective_since = prev_wm

            # Phase 1 rule: Complete ALL Poppies HTTP pulls BEFORE opening DB write / FOR UPDATE locks!
            try:
                fetched_items, next_watermark = await self._fetch_poppies_users(
                    clean_target_user=clean_target_user,
                    effective_since=effective_since,
                )
            except Exception as ex:
                self.last_error = str(ex)
                logger.warning("Poppies user sync pull failed: %s", ex)
                raise

            if not dry_run:
                role_ids_by_code = await ensure_rbac_seeded(db)
            else:
                existing_roles = (await db.execute(select(Role))).scalars().all()
                role_ids_by_code = {r.code: r.id for r in existing_roles}

            staff_role_id = role_ids_by_code.get("STORE_STAFF")
            super_admin_role_id = role_ids_by_code.get("SUPER_ADMIN")

            # Acquire row-level FOR UPDATE locks on users AFTER HTTP pull finishes
            users_stmt = select(User).order_by(User.id)
            if not dry_run:
                users_stmt = users_stmt.with_for_update()
            all_users = (await db.execute(users_stmt)).scalars().all()

            user_by_uname_lower: Dict[str, User] = {
                str(u.username or "").strip().lower(): u for u in all_users if u.username
            }
            used_emails_lower: Set[str] = {
                str(u.email or "").strip().lower() for u in all_users if u.email
            }

            all_stores = (await db.execute(select(Store).where(Store.is_active == True))).scalars().all()
            store_id_by_code: Dict[str, str] = {str(s.code).strip(): str(s.id) for s in all_stores if s.code}

            created_count = 0
            updated_count = 0
            password_synced_count = 0
            deactivated_count = 0
            reactivated_count = 0
            rehire_quarantined_count = 0
            skipped_inactive_new = 0
            skipped_portal_disabled = 0
            skipped_invalid = 0
            unchanged_count = 0
            unassigned_new_users = 0
            unmatched_branch_codes: Set[str] = set()
            preview_actions: List[Dict[str, Any]] = []
            max_seen_updated_at: Optional[datetime] = None

            for item in fetched_items:
                raw_uname = str(item.get("username") or "").strip()
                if not raw_uname or len(raw_uname) > 50:
                    skipped_invalid += 1
                    continue

                item_upd = _parse_iso_dt(item.get("updated_at"))
                if item_upd is not None and (max_seen_updated_at is None or item_upd > max_seen_updated_at):
                    max_seen_updated_at = item_upd

                uname_key = raw_uname.lower()
                existing = user_by_uname_lower.get(uname_key)
                poppies_active = _normalize_poppies_active(item)
                has_usable = bool(item.get("has_usable_password"))
                raw_hash = str(item.get("password_hash") or "").strip() if has_usable else ""
                valid_hash = raw_hash if (has_usable and _is_valid_bcrypt_hash(raw_hash)) else None

                raw_full_name = str(item.get("full_name") or "").strip()[:100]
                raw_phone = str(item.get("phone_number") or item.get("phone") or "").strip()[:20] or None
                raw_store_code = str(item.get("poppies_store_code") or item.get("branch_code") or "").strip()

                if existing is not None:
                    changes: List[str] = []
                    must_revoke = False
                    bump_authz = False

                    # Preserve existing UMP role, role_id, is_superuser, store_id, store_scope,
                    # user_stores, portal_disabled, and needs_scope_review (except Rehire Quarantine).
                    if raw_full_name and raw_full_name != existing.full_name:
                        changes.append("full_name")
                        if not dry_run:
                            existing.full_name = raw_full_name

                    if raw_phone and raw_phone != existing.phone_number:
                        changes.append("phone_number")
                        if not dry_run:
                            existing.phone_number = raw_phone

                    raw_email = str(item.get("email") or "").strip()[:100]
                    if raw_email and _BASIC_EMAIL_RE.match(raw_email):
                        cur_email_low = str(existing.email or "").strip().lower()
                        new_email_low = raw_email.lower()
                        if new_email_low != cur_email_low and new_email_low not in used_emails_lower:
                            changes.append("email")
                            used_emails_lower.discard(cur_email_low)
                            used_emails_lower.add(new_email_low)
                            if not dry_run:
                                existing.email = raw_email

                    if valid_hash and valid_hash != existing.hashed_password:
                        changes.append("password_hash")
                        password_synced_count += 1
                        must_revoke = True
                        if not dry_run:
                            existing.hashed_password = valid_hash

                    is_super_admin_user = (
                        existing.role == UserRole.SUPER_ADMIN.value
                        or bool(existing.is_superuser)
                        or (super_admin_role_id is not None and existing.role_id == super_admin_role_id)
                    )

                    if bool(existing.portal_disabled):
                        if reconcile_legacy_portal_disabled:
                            # One-time legacy reconciliation: sync is_active & auth_source while
                            # preserving portal_disabled=True, role_id, and user_stores (no quarantine).
                            if not dry_run:
                                existing.auth_source = "POPPIES_SYNCED"
                                if bool(existing.is_active) != poppies_active:
                                    existing.is_active = poppies_active
                            if bool(existing.is_active) != poppies_active:
                                changes.append("reconciled_is_active")
                            if not poppies_active:
                                must_revoke = True
                            if poppies_active:
                                skipped_portal_disabled += 1
                        elif not poppies_active:
                            # Resigned on Poppies while portal_disabled=True -> MUST mark is_active=False
                            if bool(existing.is_active):
                                changes.append("deactivated")
                                deactivated_count += 1
                                must_revoke = True
                                bump_authz = True
                                if not dry_run:
                                    existing.is_active = False
                                    existing.auth_source = "POPPIES_SYNCED"
                        else:
                            # poppies_active=True while portal_disabled=True:
                            # Login stays blocked by portal_disabled=True.
                            # For POPPIES_SYNCED rows, sync is_active=True + revoke any stray tokens;
                            # for un-reconciled legacy LOCAL rows, keep is_active as-is until reconciled.
                            skipped_portal_disabled += 1
                            if getattr(existing, "auth_source", "LOCAL") == "POPPIES_SYNCED":
                                if not dry_run:
                                    if not bool(existing.is_active):
                                        existing.is_active = True
                                        changes.append("poppies_active_under_portal_lock")
                                    await self._revoke_user_refresh_tokens(db, existing.id, now_utc)
                    else:
                        if not poppies_active and bool(existing.is_active):
                            changes.append("deactivated")
                            deactivated_count += 1
                            must_revoke = True
                            bump_authz = True
                            if not dry_run:
                                existing.is_active = False
                                existing.auth_source = "POPPIES_SYNCED"
                                if is_super_admin_user:
                                    other_sa = sum(
                                        1
                                        for u in all_users
                                        if u.id != existing.id
                                        and bool(u.is_active)
                                        and not bool(getattr(u, "portal_disabled", False))
                                        and (
                                            u.role == UserRole.SUPER_ADMIN.value
                                            or bool(u.is_superuser)
                                            or (super_admin_role_id is not None and u.role_id == super_admin_role_id)
                                        )
                                    )
                                    if other_sa == 0:
                                        logger.critical(
                                            "LAST_SUPER_ADMIN_DEACTIVATED_BY_POPPIES: username=%s user_id=%s",
                                            existing.username,
                                            existing.id,
                                        )
                        elif poppies_active and not bool(existing.is_active):
                            if reconcile_legacy_portal_disabled:
                                changes.append("reactivated")
                                reactivated_count += 1
                                bump_authz = True
                                if not dry_run:
                                    existing.is_active = True
                                    existing.auth_source = "POPPIES_SYNCED"
                            else:
                                # Q4 Rehire Quarantine
                                rehire_quarantined_count += 1
                                reactivated_count += 1
                                must_revoke = True
                                bump_authz = True
                                before_snapshot = _snapshot_user_rbac_state(existing)
                                if is_super_admin_user:
                                    changes.append("rehire_quarantined_super_admin")
                                    if not dry_run:
                                        existing.is_active = True
                                        existing.portal_disabled = True
                                        existing.needs_scope_review = True
                                        existing.auth_source = "POPPIES_SYNCED"
                                        after_snapshot = _snapshot_user_rbac_state(existing)
                                        after_snapshot["authz_version"] = int(existing.authz_version or 1) + 1
                                        logger.critical(
                                            "POPPIES_REHIRE_SUPER_ADMIN_QUARANTINED: username=%s user_id=%s",
                                            existing.username,
                                            existing.id,
                                        )
                                        db.add(
                                            RbacAuditLog(
                                                actor_user_id=None,
                                                actor_username=triggered_by[:100],
                                                target_type="USER",
                                                target_id=existing.id,
                                                target_label=existing.username[:120],
                                                action="POPPIES_REHIRE_SUPER_ADMIN_QUARANTINED",
                                                before_json=before_snapshot,
                                                after_json=after_snapshot,
                                                reason="Poppies reactivated SUPER_ADMIN account; quarantined with portal_disabled=True",
                                            )
                                        )
                                else:
                                    changes.append("rehire_quarantined")
                                    if not dry_run:
                                        existing.role_id = staff_role_id
                                        existing.role = UserRole.STAFF.value
                                        existing.is_superuser = False
                                        existing.store_scope = "UNASSIGNED"
                                        existing.store_id = None
                                        await db.execute(
                                            delete(UserStore).where(UserStore.user_id == existing.id)
                                        )
                                        await db.flush()
                                        db.expire(existing, ["assigned_stores"])
                                        existing.is_active = True
                                        existing.needs_scope_review = True
                                        existing.auth_source = "POPPIES_SYNCED"
                                        after_snapshot = _snapshot_user_rbac_state(existing)
                                        after_snapshot["authz_version"] = int(existing.authz_version or 1) + 1
                                        db.add(
                                            RbacAuditLog(
                                                actor_user_id=None,
                                                actor_username=triggered_by[:100],
                                                target_type="USER",
                                                target_id=existing.id,
                                                target_label=existing.username[:120],
                                                action="POPPIES_REHIRE_QUARANTINED",
                                                before_json=before_snapshot,
                                                after_json=after_snapshot,
                                                reason="Poppies reactivated inactive user; quarantined to STORE_STAFF + UNASSIGNED",
                                            )
                                        )

                    # Stamp auth_source='POPPIES_SYNCED' on matched Poppies users on live run
                    if not dry_run and getattr(existing, "auth_source", "LOCAL") != "POPPIES_SYNCED":
                        if not (bool(existing.portal_disabled) and not reconcile_legacy_portal_disabled and poppies_active):
                            existing.auth_source = "POPPIES_SYNCED"

                    if changes:
                        updated_count += 1
                        if not dry_run:
                            if bump_authz:
                                existing.authz_version = int(getattr(existing, "authz_version", 1) or 1) + 1
                            if must_revoke:
                                existing.token_version = int(existing.token_version or 0) + 1
                                await self._revoke_user_refresh_tokens(db, existing.id, now_utc)
                        if len(preview_actions) < 100:
                            preview_actions.append({
                                "action": "UPDATE",
                                "username": existing.username,
                                "changes": changes,
                                "preserved_role": existing.role,
                            })
                    else:
                        unchanged_count += 1
                else:
                    if not poppies_active and not include_inactive_new:
                        skipped_inactive_new += 1
                        continue

                    new_email = self._build_unique_email(item.get("email"), raw_uname, used_emails_lower)
                    assigned_store_id = store_id_by_code.get(raw_store_code) if raw_store_code else None
                    pwd_to_store = valid_hash if valid_hash else UNUSABLE_PASSWORD_SENTINEL

                    if assigned_store_id:
                        new_store_scope = "SELECTED_STORES"
                    else:
                        new_store_scope = "UNASSIGNED"
                        unassigned_new_users += 1
                        if raw_store_code:
                            unmatched_branch_codes.add(raw_store_code)

                    created_count += 1
                    if valid_hash:
                        password_synced_count += 1

                    if not dry_run:
                        new_user_id = generate_uuid()
                        new_user = User(
                            id=new_user_id,
                            username=raw_uname,
                            email=new_email,
                            hashed_password=pwd_to_store,
                            full_name=raw_full_name or raw_uname,
                            phone_number=raw_phone,
                            role=UserRole.STAFF.value,
                            role_id=staff_role_id,
                            store_id=assigned_store_id,
                            store_scope=new_store_scope,
                            auth_source="POPPIES_SYNCED",
                            authz_version=1,
                            needs_scope_review=False,
                            is_active=poppies_active,
                            portal_disabled=False,
                            is_superuser=False,
                        )
                        db.add(new_user)
                        await db.flush()
                        if assigned_store_id:
                            db.add(
                                UserStore(
                                    user_id=new_user_id,
                                    store_id=assigned_store_id,
                                    is_primary=True,
                                    created_at=now_utc,
                                )
                            )
                        user_by_uname_lower[uname_key] = new_user

                    if len(preview_actions) < 100:
                        preview_actions.append({
                            "action": "CREATE",
                            "username": raw_uname,
                            "full_name": raw_full_name or raw_uname,
                            "store_code": raw_store_code or None,
                            "store_scope": new_store_scope,
                            "has_usable_password": bool(valid_hash),
                            "is_active": poppies_active,
                        })

            if not next_watermark and max_seen_updated_at is not None:
                next_watermark = max_seen_updated_at.isoformat()

            duration_ms = int((time.monotonic() - started) * 1000)
            summary: Dict[str, Any] = {
                "success": True,
                "dry_run": dry_run,
                "mode": (
                    f"single:{clean_target_user}"
                    if clean_target_user
                    else ("full" if (full_sync or not effective_since) else "incremental")
                ),
                "triggered_by": triggered_by,
                "fetched": len(fetched_items),
                "created": created_count,
                "updated": updated_count,
                "password_synced": password_synced_count,
                "deactivated": deactivated_count,
                "reactivated": reactivated_count,
                "rehire_quarantined": rehire_quarantined_count,
                "skipped_inactive_new": skipped_inactive_new,
                "skipped_portal_disabled": skipped_portal_disabled,
                "skipped_invalid": skipped_invalid,
                "unchanged": unchanged_count,
                "unassigned_new_users": unassigned_new_users,
                "unmatched_branch_codes": sorted(unmatched_branch_codes),
                "updated_since_used": effective_since,
                "next_updated_since": next_watermark,
                "duration_ms": duration_ms,
                "preview": preview_actions,
            }

            if not dry_run:
                if not clean_target_user:
                    db.add(
                        SyncLog(
                            channel_code="POPPIES",
                            sync_type=POPPIES_USER_SYNC_TYPE,
                            status="SUCCESS",
                            total_items=len(fetched_items),
                            success_items=created_count + updated_count,
                            failed_items=skipped_invalid,
                            request_payload={
                                "triggered_by": triggered_by,
                                "full_sync": full_sync,
                                "reconcile_legacy_portal_disabled": reconcile_legacy_portal_disabled,
                                "updated_since": effective_since,
                            },
                            response_payload={
                                "created": created_count,
                                "updated": updated_count,
                                "password_synced": password_synced_count,
                                "deactivated": deactivated_count,
                                "reactivated": reactivated_count,
                                "rehire_quarantined": rehire_quarantined_count,
                                "skipped_inactive_new": skipped_inactive_new,
                                "skipped_portal_disabled": skipped_portal_disabled,
                                "unchanged": unchanged_count,
                                "unassigned_new_users": unassigned_new_users,
                                "unmatched_branch_codes": sorted(unmatched_branch_codes),
                                "next_updated_since": next_watermark,
                            },
                            duration_ms=duration_ms,
                        )
                    )
                if created_count > 0 or updated_count > 0:
                    db.add(
                        AuditSecurityLog(
                            username=triggered_by[:50],
                            event_type="POPPIES_USER_SYNC",
                            details=(
                                f"mode={summary['mode']}, fetched={len(fetched_items)}, "
                                f"created={created_count}, updated={updated_count}, "
                                f"pwd_synced={password_synced_count}, deactivated={deactivated_count}, "
                                f"rehire_quarantined={rehire_quarantined_count}"
                            ),
                        )
                    )
                await db.commit()
                self.last_sync_at = now_utc
                self.last_error = None
                self.last_summary = {k: v for k, v in summary.items() if k != "preview"}

            return summary


poppies_user_sync_service = PoppiesUserSyncService()
