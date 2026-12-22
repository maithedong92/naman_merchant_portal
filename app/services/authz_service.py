from __future__ import annotations

import csv
from dataclasses import dataclass
from datetime import datetime, timezone
import io
import json
import logging
from pathlib import Path
from typing import Any, Dict, FrozenSet, Iterable, List, Literal, Optional, Sequence, Set, Tuple

from sqlalchemy import and_, delete, desc, func, or_, select
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.orm import selectinload

from app.core.config import get_settings
from app.core.database import pg_advisory_lock
from app.core.exceptions import (
    BadRequestError,
    ConflictError,
    ForbiddenError,
    NotFoundError,
)
from app.core.rbac import (
    ALL_CAPABILITY_KEYS,
    ALL_ROUTE_KEYS,
    CAPABILITY_MAP,
    IT_LOCKED_CAPABILITIES,
    IT_LOCKED_ROUTES,
    ROLE_PRESET_MAP,
    ROLE_PRESETS,
    SENSITIVE_CAPABILITIES,
    ScopeMode,
    VALID_ROUTE_OVERRIDE_EFFECTS,
    WEB_ROUTES,
    WEB_ROUTE_BY_PATH,
    WEB_ROUTE_MAP,
    compute_effective_routes,
    ensure_rbac_seeded,
    expand_implied_permissions,
    map_legacy_role_to_v2_code,
)
from app.models.channel import Channel
from app.models.rbac import (
    RbacAuditLog,
    Role,
    RolePermission,
    RoleRoutePermission,
    UserRouteOverride,
    UserStore,
)
from app.models.store import Store, StoreChannelMapping
from app.models.user import RefreshToken, User, UserRole
from app.services.poppies_channels import get_channel_family_codes

logger = logging.getLogger("naman_portal.authz_service")
settings = get_settings()

LAST_SUPER_ADMIN_LOCK_KEY = 20261222
STORE_LEVEL_ROLE_CODES = frozenset({"STORE_STAFF", "STORE_MANAGER", "CLUSTER_MANAGER"})
READ_ONLY_LEGACY_PERMS: FrozenSet[str] = frozenset(
    {"orders.view", "inventory.view", "catalog.view", "promotions.view"}
)


def _safe_loaded_attr(obj: Any, attr_name: str, default: Any = None) -> Any:
    """Safely read an ORM attribute without triggering detached lazy loads."""
    try:
        from sqlalchemy import inspect as sa_inspect

        insp = sa_inspect(obj)
        if attr_name in insp.unloaded:
            return default
    except Exception:
        pass
    return getattr(obj, attr_name, default)


@dataclass(frozen=True)
class StoreScopeFilter:
    """Immutable branch-scope enforcement filter resolved from EffectiveAuthContext."""

    mode: Literal["ALL_STORES", "SELECTED_STORES", "UNASSIGNED"]
    allowed_store_ids: FrozenSet[str]
    allowed_store_codes: FrozenSet[str]
    primary_store_id: Optional[str] = None
    primary_store_code: Optional[str] = None

    @property
    def is_all_stores(self) -> bool:
        return self.mode == "ALL_STORES"

    @property
    def is_empty(self) -> bool:
        if self.mode == "UNASSIGNED":
            return True
        if self.mode == "SELECTED_STORES":
            return not self.allowed_store_ids and not self.allowed_store_codes
        return False

    def allows_store_id(self, store_id: Optional[str]) -> bool:
        if self.is_all_stores:
            return True
        if self.is_empty or not store_id:
            return False
        return str(store_id).strip() in self.allowed_store_ids

    def allows_store_code(self, store_code: Optional[str]) -> bool:
        if self.is_all_stores:
            return True
        if self.is_empty or not store_code:
            return False
        return str(store_code).strip() in self.allowed_store_codes

    def narrow_store_codes(self, requested: Optional[Iterable[str]] = None) -> Optional[List[str]]:
        """
        Intersect/validate requested store codes against allowed scope.
        Returns None for unbounded ALL_STORES when requested is empty/None.
        Raises ForbiddenError if a scoped user requests an unauthorized store code.
        """
        req_codes = [str(c).strip() for c in (requested or []) if str(c or "").strip()]
        if self.is_all_stores:
            return req_codes if req_codes else None
        if self.is_empty:
            if req_codes:
                raise ForbiddenError(
                    f"Tài khoản chưa được gán chi nhánh, không thể truy cập '{req_codes[0]}'."
                )
            return []
        if req_codes:
            for code in req_codes:
                if code not in self.allowed_store_codes and code not in self.allowed_store_ids:
                    raise ForbiddenError(
                        f"Bạn không có quyền thao tác trên chi nhánh '{code}'."
                    )
            return req_codes
        return sorted(self.allowed_store_codes)

    def assert_store_access(self, store_id_or_code: Optional[str]) -> None:
        if self.is_all_stores:
            return
        if self.is_empty:
            raise ForbiddenError("Tài khoản chưa được phân công chi nhánh phụ trách.")
        key = str(store_id_or_code or "").strip()
        if key and (key in self.allowed_store_ids or key in self.allowed_store_codes):
            return
        raise ForbiddenError(
            f"Bạn không có quyền thao tác trên chi nhánh '{store_id_or_code}'."
        )


@dataclass(frozen=True)
class EffectiveAuthContext:
    """Authoritative RBAC v2 authorization context for API, SSR, and services."""

    user_id: str
    username: str
    full_name: str
    role_code: str
    role_name_vi: str
    role_rank: int
    default_route: str
    store_scope: Literal["ALL_STORES", "SELECTED_STORES", "UNASSIGNED"]
    allowed_store_ids: FrozenSet[str]
    allowed_store_codes: FrozenSet[str]
    allowed_stores: Tuple[Dict[str, Any], ...]
    primary_store_id: Optional[str]
    primary_store_code: Optional[str]
    permissions: FrozenSet[str]
    auth_source: str
    authz_version: int
    role_updated_at_ts: int
    x_authz_version: str
    needs_scope_review: bool
    is_active: bool
    portal_disabled: bool
    allowed_routes: Optional[FrozenSet[str]] = None
    route_overrides: Tuple[Tuple[str, str], ...] = ()

    @property
    def scope_filter(self) -> StoreScopeFilter:
        return StoreScopeFilter(
            mode=self.store_scope,
            allowed_store_ids=self.allowed_store_ids,
            allowed_store_codes=self.allowed_store_codes,
            primary_store_id=self.primary_store_id,
            primary_store_code=self.primary_store_code,
        )

    def can(self, permission: str) -> bool:
        if not self.is_active or self.portal_disabled:
            return False
        cap = CAPABILITY_MAP.get(permission)
        if cap is None:
            return False
        if cap.scope_mode == ScopeMode.GLOBAL_ONLY and self.store_scope != "ALL_STORES":
            return False
        return permission in self.permissions

    def can_access_route(self, route_key_or_path: str) -> bool:
        if not self.is_active or self.portal_disabled or self.store_scope == "UNASSIGNED":
            return False
        raw = str(route_key_or_path or "").strip()
        route_def = WEB_ROUTE_MAP.get(raw) or WEB_ROUTE_BY_PATH.get(raw)
        if route_def is None:
            return False
        if self.role_code == "SUPER_ADMIN":
            return True
        if self.allowed_routes is not None:
            return route_def.key in self.allowed_routes
        return self.can(route_def.default_cap)

    def can_any(self, *permissions: str) -> bool:
        return any(self.can(p) for p in permissions)

    def require_permission(self, permission: str) -> None:
        if not self.can(permission):
            raise ForbiddenError(
                f"Tài khoản '{self.username}' không có quyền '{permission}' hoặc phạm vi chi nhánh không phù hợp."
            )

    async def resolve_store_by_key(
        self,
        db: Optional[AsyncSession],
        store_id_or_code: Optional[str],
    ) -> Optional[Store]:
        if db is None or not store_id_or_code:
            return None
        key = str(store_id_or_code).strip()
        if not key:
            return None
        try:
            res = await db.execute(
                select(Store).where((Store.id == key) | (Store.code == key))
            )
            store = res.scalar_one_or_none()
            if store is not None and isinstance(getattr(store, "id", None), str):
                s_id = str(store.id)
                s_code = str(getattr(store, "code", "") or "")
                if s_id == key or s_code == key:
                    return store
        except Exception:
            pass
        return None

    async def assert_store_access_by_key(
        self,
        db: Optional[AsyncSession],
        store_id_or_code: Optional[str],
    ) -> Optional[Store]:
        """Resolve Store by ID or code and enforce StoreScopeFilter (fail-closed)."""
        if self.store_scope == "ALL_STORES":
            return await self.resolve_store_by_key(db, store_id_or_code)
        if self.scope_filter.is_empty:
            raise ForbiddenError("Tài khoản chưa được phân công chi nhánh phụ trách.")
        key = str(store_id_or_code or "").strip()
        if not key:
            raise ForbiddenError("Thiếu mã chi nhánh để kiểm tra phạm vi truy cập.")
        if key in self.allowed_store_ids or key in self.allowed_store_codes:
            return await self.resolve_store_by_key(db, key)
        store = await self.resolve_store_by_key(db, key)
        if store is not None and str(store.id) in self.allowed_store_ids:
            return store
        raise ForbiddenError(
            f"Bạn không có quyền thao tác trên chi nhánh '{store_id_or_code}'."
        )

    async def assert_partner_shop_access(
        self,
        db: Optional[AsyncSession],
        channel_code: str,
        partner_shop_id_or_store_id: Optional[str],
    ) -> Optional[str]:
        """
        Verify access to an external partner shop ID (e.g., Shopee shop_id, Foody restaurant_id,
        Grab merchantID) or internal store_id/code via StoreChannelMapping -> Store.
        Fails closed on UNASSIGNED or unmapped partner_shop_id when SELECTED_STORES.
        """
        if self.store_scope == "UNASSIGNED" or self.scope_filter.is_empty:
            raise ForbiddenError("Tài khoản chưa được gán chi nhánh để thao tác trên kênh bán.")

        key = str(partner_shop_id_or_store_id or "").strip()
        resolved_store_id: Optional[str] = None

        if key and db is not None:
            family_codes = get_channel_family_codes(channel_code)
            try:
                scm_stmt = (
                    select(StoreChannelMapping)
                    .join(Channel, Channel.id == StoreChannelMapping.channel_id)
                    .where(
                        Channel.code.in_(family_codes),
                        or_(
                            StoreChannelMapping.partner_store_id == key,
                            StoreChannelMapping.store_id == key,
                        ),
                    )
                )
                scm = (await db.execute(scm_stmt)).scalars().first()
                if scm is not None and isinstance(getattr(scm, "store_id", None), str):
                    m_psid = str(getattr(scm, "partner_store_id", "") or "")
                    m_sid = str(scm.store_id)
                    if m_psid == key or m_sid == key:
                        resolved_store_id = m_sid
            except Exception:
                pass

            if resolved_store_id is None:
                store_obj = await self.resolve_store_by_key(db, key)
                if store_obj is not None:
                    resolved_store_id = str(store_obj.id)

        if self.store_scope == "ALL_STORES":
            return resolved_store_id

        # SELECTED_STORES: fail-closed unless key resolves to an allowed store
        if not key:
            raise ForbiddenError("Thiếu mã cửa hàng/shop đối tác để xác minh phạm vi chi nhánh.")

        if resolved_store_id and resolved_store_id in self.allowed_store_ids:
            return resolved_store_id

        if key in self.allowed_store_ids or key in self.allowed_store_codes:
            return self.primary_store_id or key

        raise ForbiddenError(
            f"Bạn không có quyền thao tác trên gian hàng/chi nhánh '{partner_shop_id_or_store_id}' của kênh {channel_code}."
        )

    def to_public_dict(self) -> Dict[str, Any]:
        eff_routes = (
            sorted(self.allowed_routes)
            if self.allowed_routes is not None
            else sorted(r.key for r in WEB_ROUTES if self.can_access_route(r.key))
        )
        eff_paths = [WEB_ROUTE_MAP[k].path for k in eff_routes if k in WEB_ROUTE_MAP]
        return {
            "user_id": self.user_id,
            "username": self.username,
            "full_name": self.full_name,
            "role_code": self.role_code,
            "role_name_vi": self.role_name_vi,
            "role_rank": self.role_rank,
            "permissions": sorted(self.permissions),
            "allowed_routes": eff_routes,
            "allowed_route_paths": eff_paths,
            "route_overrides": dict(self.route_overrides),
            "store_scope": self.store_scope,
            "allowed_stores": [dict(s) for s in self.allowed_stores],
            "allowed_store_codes": sorted(self.allowed_store_codes),
            "primary_store_code": self.primary_store_code,
            "default_route": self.default_route,
            "authz_version": self.authz_version,
            "auth_source": self.auth_source,
            "needs_scope_review": self.needs_scope_review,
            "x_authz_version": self.x_authz_version,
        }


class AuthZService:
    """Backend Single Source of Truth for RBAC v2 authorization, invariants, freshness, and audits."""

    @staticmethod
    def _to_epoch_ts(dt: Optional[datetime]) -> int:
        if dt is None:
            return 0
        try:
            if dt.tzinfo is None:
                dt = dt.replace(tzinfo=timezone.utc)
            return int(dt.timestamp())
        except Exception:
            return 0

    @staticmethod
    def _extract_safe_user_attrs(user: User) -> Tuple[str, str, str, bool, bool, str, int, bool, Optional[str]]:
        raw_uid = getattr(user, "id", "")
        user_id = (
            raw_uid
            if isinstance(raw_uid, str)
            else (str(raw_uid) if raw_uid is not None and type(raw_uid).__name__ != "MagicMock" else "mock-user")
        )
        raw_uname = getattr(user, "username", "")
        username = raw_uname if isinstance(raw_uname, str) else "mock-user"
        raw_fname = getattr(user, "full_name", None)
        full_name = raw_fname if isinstance(raw_fname, str) and raw_fname else username
        is_active = bool(getattr(user, "is_active", True) is True)
        portal_disabled = bool(getattr(user, "portal_disabled", False) is True)
        raw_auth_src = getattr(user, "auth_source", None)
        auth_source = raw_auth_src if isinstance(raw_auth_src, str) and raw_auth_src else "LOCAL"
        raw_azv = getattr(user, "authz_version", None)
        authz_version = raw_azv if isinstance(raw_azv, int) and not isinstance(raw_azv, bool) else 1
        needs_scope_review = bool(getattr(user, "needs_scope_review", False) is True)
        raw_role_id = getattr(user, "role_id", None)
        role_id = raw_role_id.strip() if isinstance(raw_role_id, str) and raw_role_id.strip() else None
        return (
            user_id,
            username,
            full_name,
            is_active,
            portal_disabled,
            auth_source,
            authz_version,
            needs_scope_review,
            role_id,
        )

    async def resolve_context(
        self,
        user: User,
        db: Optional[AsyncSession] = None,
    ) -> EffectiveAuthContext:
        """
        Resolve authoritative EffectiveAuthContext for `user`.
        - When `user.role_id is not None`: strictly uses DB Role + RolePermission + UserStore + Store
          (never consults `is_superuser`, never widens `store_scope` using `user.store_id`).
        - When `user.role_id is None`: uses legacy/unit-test in-memory fallback per SPEC.md §3.2.
        """
        (
            user_id,
            username,
            full_name,
            is_active,
            portal_disabled,
            auth_source,
            authz_version,
            needs_scope_review,
            role_id,
        ) = self._extract_safe_user_attrs(user)

        if role_id is not None:
            return await self._resolve_v2_context(
                user=user,
                db=db,
                user_id=user_id,
                username=username,
                full_name=full_name,
                is_active=is_active,
                portal_disabled=portal_disabled,
                auth_source=auth_source,
                authz_version=authz_version,
                needs_scope_review=needs_scope_review,
                role_id=role_id,
            )

        return await self._resolve_legacy_fallback_context(
            user=user,
            db=db,
            user_id=user_id,
            username=username,
            full_name=full_name,
            is_active=is_active,
            portal_disabled=portal_disabled,
            auth_source=auth_source,
            authz_version=authz_version,
            needs_scope_review=needs_scope_review,
        )

    def resolve_context_sync(self, user: User) -> EffectiveAuthContext:
        """Synchronous context resolution using preloaded relationships (or role_id=None fallback)."""
        (
            user_id,
            username,
            full_name,
            is_active,
            portal_disabled,
            auth_source,
            authz_version,
            needs_scope_review,
            role_id,
        ) = self._extract_safe_user_attrs(user)

        if role_id is not None:
            role_obj = _safe_loaded_attr(user, "rbac_role", None)
            if role_obj is None or str(getattr(role_obj, "id", "")) != role_id:
                return EffectiveAuthContext(
                    user_id=user_id,
                    username=username,
                    full_name=full_name,
                    role_code="UNASSIGNED",
                    role_name_vi="Vai trò chưa tải",
                    role_rank=0,
                    default_route="/admin/onboarding-pending",
                    store_scope="UNASSIGNED",
                    allowed_store_ids=frozenset(),
                    allowed_store_codes=frozenset(),
                    allowed_stores=(),
                    primary_store_id=None,
                    primary_store_code=None,
                    permissions=frozenset(),
                    auth_source=auth_source,
                    authz_version=authz_version,
                    role_updated_at_ts=0,
                    x_authz_version=f"{authz_version}:0",
                    needs_scope_review=True,
                    is_active=is_active,
                    portal_disabled=portal_disabled,
                )
            role_code = str(role_obj.code)
            raw_perms = {
                str(rp.permission_key)
                for rp in (_safe_loaded_attr(role_obj, "permissions", None) or [])
                if getattr(rp, "permission_key", None)
            }
            if not raw_perms and role_code in ROLE_PRESET_MAP:
                raw_perms = set(ROLE_PRESET_MAP[role_code].permissions)
            effective_active = bool(is_active and not portal_disabled and bool(role_obj.is_active))
            base_perms = expand_implied_permissions(raw_perms) if effective_active else frozenset()
            raw_scope = str(getattr(user, "store_scope", None) or "UNASSIGNED").upper()
            if raw_scope not in ("ALL_STORES", "SELECTED_STORES", "UNASSIGNED"):
                raw_scope = "UNASSIGNED"
            store_scope: Literal["ALL_STORES", "SELECTED_STORES", "UNASSIGNED"] = (
                raw_scope if effective_active else "UNASSIGNED"  # type: ignore[assignment]
            )
            role_route_map = {
                str(rr.route_key): bool(rr.is_allowed)
                for rr in (_safe_loaded_attr(role_obj, "route_permissions", None) or [])
                if getattr(rr, "route_key", None)
            }
            user_override_map = {
                str(uo.route_key): str(uo.effect).upper()
                for uo in (_safe_loaded_attr(user, "route_overrides", None) or [])
                if getattr(uo, "route_key", None) and getattr(uo, "effect", None)
            }
            allowed_routes, granted_view_caps = compute_effective_routes(
                role_code=role_code,
                effective_active=effective_active,
                store_scope=store_scope,
                base_permissions=base_perms,
                role_route_map=role_route_map,
                user_override_map=user_override_map,
            )
            permissions = (
                expand_implied_permissions(raw_perms | granted_view_caps)
                if effective_active
                else frozenset()
            )
            allowed_stores_list: List[Dict[str, Any]] = []
            allowed_ids: Set[str] = set()
            allowed_codes: Set[str] = set()
            primary_id: Optional[str] = None
            primary_code: Optional[str] = None
            if store_scope == "SELECTED_STORES":
                for us in (_safe_loaded_attr(user, "assigned_stores", None) or []):
                    sid = str(getattr(us, "store_id", "") or "")
                    if not sid:
                        continue
                    st = _safe_loaded_attr(us, "store", None)
                    scode = str(getattr(st, "code", "") or "") if st is not None else ""
                    sname = str(getattr(st, "name", "") or scode or sid) if st is not None else sid
                    is_prim = bool(getattr(us, "is_primary", False))
                    allowed_ids.add(sid)
                    if scode:
                        allowed_codes.add(scode)
                    allowed_stores_list.append(
                        {"id": sid, "code": scode or sid, "name": sname, "is_primary": is_prim}
                    )
                    if is_prim and primary_id is None:
                        primary_id = sid
                        primary_code = scode or None
                if primary_id is None and allowed_stores_list:
                    primary_id = allowed_stores_list[0]["id"]
                    primary_code = allowed_stores_list[0]["code"]
            role_ts = self._to_epoch_ts(getattr(role_obj, "updated_at", None))
            default_route = "/admin/onboarding-pending" if store_scope == "UNASSIGNED" else str(role_obj.default_route or "/admin")
            return EffectiveAuthContext(
                user_id=user_id,
                username=username,
                full_name=full_name,
                role_code=role_code,
                role_name_vi=str(role_obj.name_vi),
                role_rank=int(role_obj.role_rank),
                default_route=default_route,
                store_scope=store_scope,
                allowed_store_ids=frozenset(allowed_ids),
                allowed_store_codes=frozenset(allowed_codes),
                allowed_stores=tuple(allowed_stores_list),
                primary_store_id=primary_id,
                primary_store_code=primary_code,
                permissions=permissions,
                auth_source=auth_source,
                authz_version=authz_version,
                role_updated_at_ts=role_ts,
                x_authz_version=f"{authz_version}:{role_ts}",
                needs_scope_review=needs_scope_review,
                is_active=is_active,
                portal_disabled=portal_disabled,
                allowed_routes=allowed_routes,
                route_overrides=tuple(sorted(user_override_map.items())),
            )

        return self._build_legacy_sync_context(
            user=user,
            user_id=user_id,
            username=username,
            full_name=full_name,
            is_active=is_active,
            portal_disabled=portal_disabled,
            auth_source=auth_source,
            authz_version=authz_version,
            needs_scope_review=needs_scope_review,
        )

    def _build_legacy_sync_context(
        self,
        *,
        user: User,
        user_id: str,
        username: str,
        full_name: str,
        is_active: bool,
        portal_disabled: bool,
        auth_source: str,
        authz_version: int,
        needs_scope_review: bool,
    ) -> EffectiveAuthContext:
        raw_role = getattr(user, "role", UserRole.STAFF.value)
        role_str = (
            raw_role.value
            if isinstance(raw_role, UserRole)
            else (raw_role if isinstance(raw_role, str) and raw_role else UserRole.STAFF.value)
        )
        is_superuser = bool(getattr(user, "is_superuser", False) is True)
        legacy_store_id = getattr(user, "store_id", None)
        legacy_store_id_str = (
            legacy_store_id.strip()
            if isinstance(legacy_store_id, str) and legacy_store_id.strip()
            else None
        )
        effective_active = bool(is_active and not portal_disabled)

        if role_str == UserRole.READ_ONLY.value and not is_superuser:
            role_code = "READ_ONLY"
            role_name_vi = "Chỉ xem (Legacy)"
            role_rank = 10
            default_route = "/admin/orders"
            base_perms = READ_ONLY_LEGACY_PERMS
            store_scope: Literal["ALL_STORES", "SELECTED_STORES", "UNASSIGNED"] = (
                "SELECTED_STORES" if legacy_store_id_str else "UNASSIGNED"
            )
        else:
            mapped_code = map_legacy_role_to_v2_code(
                role_str,
                store_id=legacy_store_id_str,
                is_superuser=is_superuser,
            ) or "STORE_STAFF"
            preset = ROLE_PRESET_MAP.get(mapped_code) or ROLE_PRESET_MAP["STORE_STAFF"]
            role_code = preset.code
            role_name_vi = preset.name_vi
            role_rank = preset.role_rank
            default_route = preset.default_route
            base_perms = preset.permissions
            if "ALL_STORES" in preset.allowed_scopes:
                store_scope = "ALL_STORES"
            elif legacy_store_id_str:
                store_scope = "SELECTED_STORES"
            else:
                store_scope = "UNASSIGNED"

        permissions = expand_implied_permissions(base_perms) if effective_active else frozenset()
        if not effective_active:
            store_scope = "UNASSIGNED"

        allowed_stores_list: List[Dict[str, Any]] = []
        allowed_ids: Set[str] = set()
        allowed_codes: Set[str] = set()
        primary_id: Optional[str] = None
        primary_code: Optional[str] = None

        if store_scope == "SELECTED_STORES" and legacy_store_id_str:
            store_obj = _safe_loaded_attr(user, "store", None)
            if store_obj is not None and str(getattr(store_obj, "id", "")) != legacy_store_id_str:
                store_obj = None
            scode = str(getattr(store_obj, "code", "") or "") if store_obj is not None else ""
            sname = (
                str(getattr(store_obj, "name", "") or scode or legacy_store_id_str)
                if store_obj is not None
                else legacy_store_id_str
            )
            allowed_ids.add(legacy_store_id_str)
            if scode:
                allowed_codes.add(scode)
            allowed_stores_list.append(
                {"id": legacy_store_id_str, "code": scode or legacy_store_id_str, "name": sname, "is_primary": True}
            )
            primary_id = legacy_store_id_str
            primary_code = scode or None

        if store_scope == "UNASSIGNED":
            default_route = "/admin/onboarding-pending"

        return EffectiveAuthContext(
            user_id=user_id,
            username=username,
            full_name=full_name,
            role_code=role_code,
            role_name_vi=role_name_vi,
            role_rank=role_rank,
            default_route=default_route,
            store_scope=store_scope,
            allowed_store_ids=frozenset(allowed_ids),
            allowed_store_codes=frozenset(allowed_codes),
            allowed_stores=tuple(allowed_stores_list),
            primary_store_id=primary_id,
            primary_store_code=primary_code,
            permissions=permissions,
            auth_source=auth_source,
            authz_version=authz_version,
            role_updated_at_ts=0,
            x_authz_version=f"{authz_version}:0",
            needs_scope_review=needs_scope_review,
            is_active=is_active,
            portal_disabled=portal_disabled,
        )

    async def _resolve_v2_context(
        self,
        *,
        user: User,
        db: Optional[AsyncSession],
        user_id: str,
        username: str,
        full_name: str,
        is_active: bool,
        portal_disabled: bool,
        auth_source: str,
        authz_version: int,
        needs_scope_review: bool,
        role_id: str,
    ) -> EffectiveAuthContext:
        role_obj: Optional[Role] = None
        loaded_role = _safe_loaded_attr(user, "rbac_role", None)
        if loaded_role is not None and str(getattr(loaded_role, "id", "")) == role_id:
            role_obj = loaded_role

        if db is not None and (
            role_obj is None
            or _safe_loaded_attr(role_obj, "permissions", None) is None
            or _safe_loaded_attr(role_obj, "route_permissions", None) is None
        ):
            try:
                res = await db.execute(
                    select(Role)
                    .options(
                        selectinload(Role.permissions),
                        selectinload(Role.route_permissions),
                    )
                    .where(Role.id == role_id)
                )
                fetched_role = res.scalar_one_or_none()
                if fetched_role is not None and str(getattr(fetched_role, "id", "")) == role_id:
                    role_obj = fetched_role
            except Exception:
                pass

        if role_obj is None:
            # Unknown role_id fails closed
            return EffectiveAuthContext(
                user_id=user_id,
                username=username,
                full_name=full_name,
                role_code="UNASSIGNED",
                role_name_vi="Vai trò không hợp lệ",
                role_rank=0,
                default_route="/admin/onboarding-pending",
                store_scope="UNASSIGNED",
                allowed_store_ids=frozenset(),
                allowed_store_codes=frozenset(),
                allowed_stores=(),
                primary_store_id=None,
                primary_store_code=None,
                permissions=frozenset(),
                auth_source=auth_source,
                authz_version=authz_version,
                role_updated_at_ts=0,
                x_authz_version=f"{authz_version}:0",
                needs_scope_review=True,
                is_active=is_active,
                portal_disabled=portal_disabled,
            )

        role_code = str(role_obj.code)
        role_name_vi = str(role_obj.name_vi)
        role_rank = int(role_obj.role_rank)
        role_is_active = bool(role_obj.is_active)
        role_updated_ts = self._to_epoch_ts(getattr(role_obj, "updated_at", None))
        default_route = str(role_obj.default_route or "/admin")

        # Extract granted permissions (DB RolePermission or preset fallback if unloaded without DB)
        raw_perms: Set[str] = set()
        role_perms_rel = _safe_loaded_attr(role_obj, "permissions", None)
        if role_perms_rel is not None:
            for rp in role_perms_rel:
                pk = getattr(rp, "permission_key", None)
                if pk:
                    raw_perms.add(str(pk))
        elif db is not None:
            try:
                rp_res = await db.execute(
                    select(RolePermission.permission_key).where(RolePermission.role_id == role_id)
                )
                for pk in rp_res.scalars().all():
                    if pk:
                        raw_perms.add(str(pk))
            except Exception:
                preset = ROLE_PRESET_MAP.get(role_code)
                if preset:
                    raw_perms.update(preset.permissions)
        else:
            preset = ROLE_PRESET_MAP.get(role_code)
            if preset:
                raw_perms.update(preset.permissions)

        effective_active = bool(is_active and not portal_disabled and role_is_active)
        base_permissions = expand_implied_permissions(raw_perms) if effective_active else frozenset()

        raw_scope = str(getattr(user, "store_scope", None) or "UNASSIGNED").upper()
        if raw_scope not in ("ALL_STORES", "SELECTED_STORES", "UNASSIGNED"):
            raw_scope = "UNASSIGNED"
        store_scope: Literal["ALL_STORES", "SELECTED_STORES", "UNASSIGNED"] = raw_scope  # type: ignore[assignment]

        if not effective_active:
            store_scope = "UNASSIGNED"

        # Load role-level route overrides and per-user route overrides
        role_route_map: Dict[str, bool] = {}
        role_routes_rel = _safe_loaded_attr(role_obj, "route_permissions", None)
        if role_routes_rel is not None:
            for rr in role_routes_rel:
                rk = getattr(rr, "route_key", None)
                if rk:
                    role_route_map[str(rk)] = bool(getattr(rr, "is_allowed", True))
        elif db is not None:
            try:
                rr_res = await db.execute(
                    select(RoleRoutePermission).where(RoleRoutePermission.role_id == role_id)
                )
                for rr in rr_res.scalars().all():
                    if getattr(rr, "route_key", None):
                        role_route_map[str(rr.route_key)] = bool(rr.is_allowed)
            except Exception:
                pass

        user_override_map: Dict[str, str] = {}
        user_overrides_rel = _safe_loaded_attr(user, "route_overrides", None)
        if user_overrides_rel is not None:
            for uo in user_overrides_rel:
                rk = getattr(uo, "route_key", None)
                eff = getattr(uo, "effect", None)
                if rk and eff:
                    user_override_map[str(rk)] = str(eff).upper()
        elif db is not None:
            try:
                uo_res = await db.execute(
                    select(UserRouteOverride).where(UserRouteOverride.user_id == user_id)
                )
                for uo in uo_res.scalars().all():
                    if getattr(uo, "route_key", None) and getattr(uo, "effect", None):
                        user_override_map[str(uo.route_key)] = str(uo.effect).upper()
            except Exception:
                pass

        allowed_routes, granted_view_caps = compute_effective_routes(
            role_code=role_code,
            effective_active=effective_active,
            store_scope=store_scope,
            base_permissions=base_permissions,
            role_route_map=role_route_map,
            user_override_map=user_override_map,
        )
        permissions = (
            expand_implied_permissions(raw_perms | granted_view_caps)
            if effective_active
            else frozenset()
        )

        allowed_stores_list: List[Dict[str, Any]] = []
        allowed_ids: Set[str] = set()
        allowed_codes: Set[str] = set()
        primary_store_id: Optional[str] = None
        primary_store_code: Optional[str] = None

        if store_scope == "SELECTED_STORES":
            us_rows = _safe_loaded_attr(user, "assigned_stores", None)
            if db is not None and us_rows is None:
                try:
                    us_res = await db.execute(
                        select(UserStore)
                        .options(selectinload(UserStore.store))
                        .where(UserStore.user_id == user_id)
                    )
                    rows = us_res.scalars().all()
                    if all(str(getattr(r, "user_id", "")) == user_id for r in rows):
                        us_rows = rows
                except Exception:
                    us_rows = []

            for us in (us_rows or []):
                st = _safe_loaded_attr(us, "store", None)
                sid = str(getattr(us, "store_id", "") or "")
                if st is None and db is not None and sid:
                    try:
                        st_res = await db.execute(select(Store).where(Store.id == sid))
                        candidate = st_res.scalar_one_or_none()
                        if candidate is not None and str(getattr(candidate, "id", "")) == sid:
                            st = candidate
                    except Exception:
                        st = None
                if not sid:
                    continue
                is_prim = bool(getattr(us, "is_primary", False))
                scode = str(getattr(st, "code", "") or "") if st is not None else ""
                sname = str(getattr(st, "name", "") or scode or sid) if st is not None else sid
                allowed_ids.add(sid)
                if scode:
                    allowed_codes.add(scode)
                allowed_stores_list.append(
                    {
                        "id": sid,
                        "code": scode or sid,
                        "name": sname,
                        "is_primary": is_prim,
                    }
                )
                if is_prim and primary_store_id is None:
                    primary_store_id = sid
                    primary_store_code = scode or None

            if primary_store_id is None and allowed_stores_list:
                primary_store_id = allowed_stores_list[0]["id"]
                primary_store_code = allowed_stores_list[0]["code"]

        if store_scope == "UNASSIGNED":
            default_route = "/admin/onboarding-pending"

        return EffectiveAuthContext(
            user_id=user_id,
            username=username,
            full_name=full_name,
            role_code=role_code,
            role_name_vi=role_name_vi,
            role_rank=role_rank,
            default_route=default_route,
            store_scope=store_scope,
            allowed_store_ids=frozenset(allowed_ids),
            allowed_store_codes=frozenset(allowed_codes),
            allowed_stores=tuple(allowed_stores_list),
            primary_store_id=primary_store_id,
            primary_store_code=primary_store_code,
            permissions=permissions,
            auth_source=auth_source,
            authz_version=authz_version,
            role_updated_at_ts=role_updated_ts,
            x_authz_version=f"{authz_version}:{role_updated_ts}",
            needs_scope_review=needs_scope_review,
            is_active=is_active,
            portal_disabled=portal_disabled,
            allowed_routes=allowed_routes,
            route_overrides=tuple(sorted(user_override_map.items())),
        )

    async def _resolve_legacy_fallback_context(
        self,
        *,
        user: User,
        db: Optional[AsyncSession],
        user_id: str,
        username: str,
        full_name: str,
        is_active: bool,
        portal_disabled: bool,
        auth_source: str,
        authz_version: int,
        needs_scope_review: bool,
    ) -> EffectiveAuthContext:
        raw_role = getattr(user, "role", UserRole.STAFF.value)
        role_str = (
            raw_role.value
            if isinstance(raw_role, UserRole)
            else (raw_role if isinstance(raw_role, str) and raw_role else UserRole.STAFF.value)
        )
        is_superuser = bool(getattr(user, "is_superuser", False) is True)
        legacy_store_id = getattr(user, "store_id", None)
        legacy_store_id_str = (
            legacy_store_id.strip()
            if isinstance(legacy_store_id, str) and legacy_store_id.strip()
            else None
        )

        effective_active = bool(is_active and not portal_disabled)

        if role_str == UserRole.READ_ONLY.value and not is_superuser:
            role_code = "READ_ONLY"
            role_name_vi = "Chỉ xem (Legacy)"
            role_rank = 10
            default_route = "/admin/orders"
            base_perms = READ_ONLY_LEGACY_PERMS
            store_scope: Literal["ALL_STORES", "SELECTED_STORES", "UNASSIGNED"] = (
                "SELECTED_STORES" if legacy_store_id_str else "UNASSIGNED"
            )
        else:
            mapped_code = map_legacy_role_to_v2_code(
                role_str,
                store_id=legacy_store_id_str,
                is_superuser=is_superuser,
            ) or "STORE_STAFF"
            preset = ROLE_PRESET_MAP.get(mapped_code) or ROLE_PRESET_MAP["STORE_STAFF"]
            role_code = preset.code
            role_name_vi = preset.name_vi
            role_rank = preset.role_rank
            default_route = preset.default_route
            base_perms = preset.permissions
            if "ALL_STORES" in preset.allowed_scopes:
                store_scope = "ALL_STORES"
            elif legacy_store_id_str:
                store_scope = "SELECTED_STORES"
            else:
                store_scope = "UNASSIGNED"

        permissions = expand_implied_permissions(base_perms) if effective_active else frozenset()
        if not effective_active:
            store_scope = "UNASSIGNED"

        allowed_stores_list: List[Dict[str, Any]] = []
        allowed_ids: Set[str] = set()
        allowed_codes: Set[str] = set()
        primary_store_id: Optional[str] = None
        primary_store_code: Optional[str] = None

        if store_scope == "SELECTED_STORES" and legacy_store_id_str:
            store_obj = _safe_loaded_attr(user, "store", None)
            if store_obj is not None and str(getattr(store_obj, "id", "")) != legacy_store_id_str:
                store_obj = None
            if store_obj is None and db is not None:
                try:
                    st_res = await db.execute(select(Store).where(Store.id == legacy_store_id_str))
                    candidate = st_res.scalar_one_or_none()
                    if candidate is not None and str(getattr(candidate, "id", "")) == legacy_store_id_str:
                        store_obj = candidate
                except Exception:
                    store_obj = None

            scode = (
                str(getattr(store_obj, "code", "") or "")
                if store_obj is not None
                else ""
            )
            sname = (
                str(getattr(store_obj, "name", "") or scode or legacy_store_id_str)
                if store_obj is not None
                else legacy_store_id_str
            )
            allowed_ids.add(legacy_store_id_str)
            if scode:
                allowed_codes.add(scode)
            allowed_stores_list.append(
                {
                    "id": legacy_store_id_str,
                    "code": scode or legacy_store_id_str,
                    "name": sname,
                    "is_primary": True,
                }
            )
            primary_store_id = legacy_store_id_str
            primary_store_code = scode or None

        if store_scope == "UNASSIGNED":
            default_route = "/admin/onboarding-pending"

        return EffectiveAuthContext(
            user_id=user_id,
            username=username,
            full_name=full_name,
            role_code=role_code,
            role_name_vi=role_name_vi,
            role_rank=role_rank,
            default_route=default_route,
            store_scope=store_scope,
            allowed_store_ids=frozenset(allowed_ids),
            allowed_store_codes=frozenset(allowed_codes),
            allowed_stores=tuple(allowed_stores_list),
            primary_store_id=primary_store_id,
            primary_store_code=primary_store_code,
            permissions=permissions,
            auth_source=auth_source,
            authz_version=authz_version,
            role_updated_at_ts=0,
            x_authz_version=f"{authz_version}:0",
            needs_scope_review=needs_scope_review,
            is_active=is_active,
            portal_disabled=portal_disabled,
        )

    # ==========================================================================
    # Tier-2 Hard Session Kill & Atomic Audit Trail
    # ==========================================================================

    async def kill_user_sessions(
        self,
        db: AsyncSession,
        user: User,
        now: Optional[datetime] = None,
    ) -> None:
        """Increment token_version & authz_version and revoke all active RefreshTokens."""
        ts = now or datetime.now(timezone.utc)
        user.token_version = int(getattr(user, "token_version", 0) or 0) + 1
        user.authz_version = int(getattr(user, "authz_version", 1) or 1) + 1
        rt_res = await db.execute(
            select(RefreshToken).where(
                RefreshToken.user_id == user.id,
                RefreshToken.revoked_at.is_(None),
            )
        )
        for tok in rt_res.scalars().all():
            tok.revoked_at = ts

    async def bulk_kill_role_sessions(
        self,
        db: AsyncSession,
        role_id: str,
        now: Optional[datetime] = None,
    ) -> int:
        """Hard-kill active sessions for every user holding `role_id`."""
        ts = now or datetime.now(timezone.utc)
        users_res = await db.execute(select(User).where(User.role_id == role_id))
        users = list(users_res.scalars().all())
        if not users:
            return 0
        user_ids = [u.id for u in users]
        for u in users:
            u.token_version = int(getattr(u, "token_version", 0) or 0) + 1
            u.authz_version = int(getattr(u, "authz_version", 1) or 1) + 1
        rt_res = await db.execute(
            select(RefreshToken).where(
                RefreshToken.user_id.in_(user_ids),
                RefreshToken.revoked_at.is_(None),
            )
        )
        for tok in rt_res.scalars().all():
            tok.revoked_at = ts
        return len(users)

    async def record_rbac_audit(
        self,
        db: AsyncSession,
        *,
        actor_ctx: Optional[EffectiveAuthContext],
        actor_user: Optional[User] = None,
        target_type: Literal["USER", "ROLE", "BULK"],
        target_id: str,
        target_label: Optional[str],
        action: str,
        before_json: Optional[Dict[str, Any]] = None,
        after_json: Optional[Dict[str, Any]] = None,
        reason: Optional[str] = None,
        ip_address: Optional[str] = None,
        user_agent: Optional[str] = None,
    ) -> RbacAuditLog:
        """Write an atomic RbacAuditLog row inside the caller's AsyncSession transaction (never swallowed)."""
        actor_uid = (
            actor_ctx.user_id
            if actor_ctx is not None
            else (str(actor_user.id) if actor_user is not None else None)
        )
        actor_uname = (
            actor_ctx.username
            if actor_ctx is not None
            else (str(actor_user.username) if actor_user is not None else None)
        )
        entry = RbacAuditLog(
            actor_user_id=actor_uid,
            actor_username=actor_uname,
            target_type=target_type,
            target_id=str(target_id),
            target_label=target_label,
            action=action,
            before_json=before_json,
            after_json=after_json,
            reason=reason,
            ip_address=ip_address,
            user_agent=(user_agent[:255] if user_agent else None),
        )
        db.add(entry)
        await db.flush()
        return entry

    # ==========================================================================
    # 4 Privilege-Escalation Invariants & Mutations
    # ==========================================================================

    @staticmethod
    def _validate_store_count(store_ids: Sequence[str]) -> None:
        max_stores = int(getattr(settings, "RBAC_MAX_STORES_PER_USER", 1) or 1)
        if len(store_ids) > max_stores:
            raise BadRequestError(
                f"Ở giai đoạn hiện tại, mỗi tài khoản chỉ được gán tối đa {max_stores} chi nhánh."
            )

    @staticmethod
    def _validate_scope_role_compatibility(
        role: Role,
        store_scope: str,
        store_ids: Sequence[str],
    ) -> None:
        if store_scope not in ("ALL_STORES", "SELECTED_STORES", "UNASSIGNED"):
            raise BadRequestError(f"store_scope '{store_scope}' không hợp lệ.")
        allowed_scopes = list(role.allowed_scopes or [])
        if store_scope not in allowed_scopes:
            raise BadRequestError(
                f"Vai trò '{role.code}' không hỗ trợ phạm vi chi nhánh '{store_scope}' (cho phép: {', '.join(allowed_scopes)})."
            )
        if store_scope == "SELECTED_STORES":
            if len(store_ids) < 1:
                raise BadRequestError("Phạm vi SELECTED_STORES yêu cầu chọn ít nhất 1 chi nhánh.")
            AuthZService._validate_store_count(store_ids)
        else:
            if len(store_ids) > 0:
                raise BadRequestError(
                    f"Phạm vi {store_scope} không được phép gán danh sách chi nhánh."
                )

    async def assert_actor_can_mutate_user(
        self,
        db: AsyncSession,
        actor_ctx: EffectiveAuthContext,
        target_ctx: EffectiveAuthContext,
        *,
        new_role: Role,
        new_role_perms: FrozenSet[str],
        new_store_scope: str,
        new_store_ids: Sequence[str],
        new_is_active: Optional[bool] = None,
        new_portal_disabled: Optional[bool] = None,
    ) -> None:
        """Enforce Strict Rank Dominance, self-lockout protection, active role check, and scope-role compatibility."""
        # Invariant 2A: Self-lockout forbidden across ALL actors (including SUPER_ADMIN)
        if actor_ctx.user_id == target_ctx.user_id:
            if (
                new_is_active is False
                or new_portal_disabled is True
                or (target_ctx.role_code == "SUPER_ADMIN" and new_role.code != "SUPER_ADMIN")
                or (target_ctx.store_scope == "ALL_STORES" and new_store_scope != "ALL_STORES")
            ):
                raise ForbiddenError(
                    "Không thể tự vô hiệu hóa, tự hạ quyền hoặc tự thu hẹp phạm vi chi nhánh của chính mình."
                )

        # Invariant 1: Strict Rank Dominance for non-system.admin actors (e.g. HEAD_OFFICE_MANAGER)
        if not actor_ctx.can("system.admin"):
            if actor_ctx.role_rank <= target_ctx.role_rank:
                raise ForbiddenError(
                    f"Không đủ thứ bậc để chỉnh sửa tài khoản có vai trò ngang hoặc cao hơn ({target_ctx.role_code})."
                )
            if actor_ctx.role_rank <= int(new_role.role_rank):
                raise ForbiddenError(
                    f"Không thể gán vai trò ngang hoặc cao hơn vai trò hiện tại của bạn ({new_role.code})."
                )
            if not (new_role_perms < actor_ctx.permissions):
                raise ForbiddenError(
                    "Không thể gán vai trò có tập quyền không phải tập con thực sự của quyền bạn đang giữ."
                )
            if new_store_scope == "ALL_STORES" and actor_ctx.store_scope != "ALL_STORES":
                raise ForbiddenError("Không thể cấp phạm vi ALL_STORES ngoài phạm vi của bạn.")
            if new_store_ids and actor_ctx.store_scope != "ALL_STORES":
                if not set(new_store_ids).issubset(actor_ctx.allowed_store_ids):
                    raise ForbiddenError("Không thể gán chi nhánh nằm ngoài phạm vi quản lý của bạn.")

        if not new_role.is_active:
            raise BadRequestError(
                f"Vai trò '{new_role.code}' hiện chưa được kích hoạt trong giai đoạn này."
            )

        self._validate_scope_role_compatibility(new_role, new_store_scope, new_store_ids)

    async def assert_not_last_super_admin(
        self,
        db: AsyncSession,
        *,
        target_user: User,
        target_ctx: EffectiveAuthContext,
        will_be_active: bool,
        will_be_portal_disabled: bool,
        new_role_code: str,
    ) -> None:
        """
        Invariant 2B: Advisory lock 20261222 + deterministic FOR UPDATE check ensuring >= 1 active,
        non-disabled SUPER_ADMIN remains after mutation. Raises 409 LAST_SUPER_ADMIN_PROTECTED.
        """
        currently_active_sa = bool(
            target_ctx.is_active
            and not target_ctx.portal_disabled
            and target_ctx.role_code == "SUPER_ADMIN"
        )
        remains_active_sa = bool(
            will_be_active and not will_be_portal_disabled and new_role_code == "SUPER_ADMIN"
        )
        if not currently_active_sa or remains_active_sa:
            return

        async with pg_advisory_lock(LAST_SUPER_ADMIN_LOCK_KEY, db=db, blocking=True):
            sa_role = (
                await db.execute(select(Role).where(Role.code == "SUPER_ADMIN"))
            ).scalar_one_or_none()
            sa_conditions = [
                User.id != target_user.id,
                User.is_active.is_(True),
                User.portal_disabled.is_(False),
            ]
            legacy_sa_cond = and_(
                User.role_id.is_(None),
                or_(
                    User.role == UserRole.SUPER_ADMIN.value,
                    User.is_superuser.is_(True),
                ),
            )
            if sa_role is not None:
                sa_conditions.append(or_(User.role_id == sa_role.id, legacy_sa_cond))
            else:
                sa_conditions.append(legacy_sa_cond)
            stmt = select(User.id).where(*sa_conditions).order_by(User.id.asc())
            bind = getattr(db, "bind", None)
            if getattr(getattr(bind, "dialect", None), "name", None) == "postgresql":
                stmt = stmt.with_for_update()
            remaining_ids = list((await db.execute(stmt)).scalars().all())
            if len(remaining_ids) < 1:
                err = ConflictError(
                    "Không thể vô hiệu hóa, chặn Portal hoặc hạ quyền SUPER_ADMIN đang hoạt động cuối cùng của hệ thống."
                )
                err.error_code = "LAST_SUPER_ADMIN_PROTECTED"
                raise err

    async def _load_role_and_perms(
        self,
        db: AsyncSession,
        role_code: str,
    ) -> Tuple[Role, FrozenSet[str]]:
        await ensure_rbac_seeded(db)
        role_row = (
            await db.execute(
                select(Role)
                .options(selectinload(Role.permissions))
                .where(Role.code == role_code.strip().upper())
            )
        ).scalar_one_or_none()
        if role_row is None:
            raise BadRequestError(f"Vai trò '{role_code}' không tồn tại.")
        raw_keys = {rp.permission_key for rp in (role_row.permissions or [])}
        return role_row, expand_implied_permissions(raw_keys)

    async def _resolve_valid_stores(
        self,
        db: AsyncSession,
        store_ids: Sequence[str],
    ) -> Dict[str, Store]:
        if not store_ids:
            return {}
        unique_ids = list(dict.fromkeys(str(sid).strip() for sid in store_ids if str(sid or "").strip()))
        rows = (
            await db.execute(
                select(Store).where(
                    or_(Store.id.in_(unique_ids), Store.code.in_(unique_ids))
                )
            )
        ).scalars().all()
        by_key: Dict[str, Store] = {}
        for st in rows:
            by_key[str(st.id)] = st
            by_key[str(st.code)] = st
        missing = [k for k in unique_ids if k not in by_key]
        if missing:
            raise NotFoundError("Store", missing[0])
        return by_key

    async def assign_user_stores(
        self,
        db: AsyncSession,
        *,
        actor_ctx: EffectiveAuthContext,
        target_user_id: str,
        store_scope: str,
        store_ids: List[str],
        primary_store_id: Optional[str] = None,
        role_code: Optional[str] = None,
        needs_scope_review: Optional[bool] = None,
        assignment_note: Optional[str] = None,
        reason: Optional[str] = None,
        ip_address: Optional[str] = None,
        user_agent: Optional[str] = None,
    ) -> User:
        """Update a user's store_scope, user_stores, and optional role atomically with audit + freshness."""
        await ensure_rbac_seeded(db)
        user = (
            await db.execute(
                select(User)
                .options(selectinload(User.store), selectinload(User.rbac_role), selectinload(User.assigned_stores))
                .where(User.id == target_user_id)
                .with_for_update()
            )
        ).scalar_one_or_none()
        if user is None:
            raise NotFoundError("User", target_user_id)

        target_ctx = await self.resolve_context(user, db)
        effective_role_code = (role_code or target_ctx.role_code or "STORE_STAFF").strip().upper()
        if effective_role_code == "READ_ONLY":
            effective_role_code = "FINANCE_AUDITOR"
        new_role, new_role_perms = await self._load_role_and_perms(db, effective_role_code)

        # Normalize requested store IDs (accept UUID or Store.code)
        store_map = await self._resolve_valid_stores(db, store_ids)
        normalized_store_ids = list(
            dict.fromkeys(str(store_map[str(k).strip()].id) for k in store_ids if str(k or "").strip())
        )
        normalized_scope = str(store_scope or "UNASSIGNED").strip().upper()

        await self.assert_actor_can_mutate_user(
            db,
            actor_ctx,
            target_ctx,
            new_role=new_role,
            new_role_perms=new_role_perms,
            new_store_scope=normalized_scope,
            new_store_ids=normalized_store_ids,
        )
        await self.assert_not_last_super_admin(
            db,
            target_user=user,
            target_ctx=target_ctx,
            will_be_active=bool(user.is_active),
            will_be_portal_disabled=bool(getattr(user, "portal_disabled", False)),
            new_role_code=new_role.code,
        )

        resolved_primary_id: Optional[str] = None
        if normalized_scope == "SELECTED_STORES":
            if primary_store_id:
                pmap = await self._resolve_valid_stores(db, [primary_store_id])
                cand_id = str(pmap[str(primary_store_id).strip()].id)
                if cand_id not in normalized_store_ids:
                    raise BadRequestError("Chi nhánh chính (primary_store_id) phải nằm trong danh sách store_ids.")
                resolved_primary_id = cand_id
            else:
                resolved_primary_id = normalized_store_ids[0]

        before_snapshot = {
            "role_code": target_ctx.role_code,
            "store_scope": target_ctx.store_scope,
            "store_ids": sorted(target_ctx.allowed_store_ids),
            "primary_store_id": target_ctx.primary_store_id,
            "needs_scope_review": bool(user.needs_scope_review),
            "assignment_note": user.assignment_note,
        }

        old_store_ids = set(target_ctx.allowed_store_ids)
        new_store_id_set = set(normalized_store_ids)
        is_demotion = int(new_role.role_rank) < int(target_ctx.role_rank)
        is_scope_shrink = (
            (target_ctx.store_scope == "ALL_STORES" and normalized_scope != "ALL_STORES")
            or (normalized_scope == "UNASSIGNED" and target_ctx.store_scope != "UNASSIGNED")
            or bool(old_store_ids - new_store_id_set)
        )

        preset = ROLE_PRESET_MAP.get(new_role.code)
        user.role_id = new_role.id
        if preset:
            user.role = preset.legacy_role
        user.is_superuser = new_role.code == "SUPER_ADMIN"
        user.store_scope = normalized_scope
        user.store_id = resolved_primary_id if normalized_scope == "SELECTED_STORES" else None
        if needs_scope_review is not None:
            user.needs_scope_review = bool(needs_scope_review)
        if assignment_note is not None:
            user.assignment_note = assignment_note.strip() or None

        await db.execute(delete(UserStore).where(UserStore.user_id == user.id))
        await db.flush()
        db.expire(user, ["assigned_stores"])
        if normalized_scope == "SELECTED_STORES":
            for sid in normalized_store_ids:
                db.add(
                    UserStore(
                        user_id=user.id,
                        store_id=sid,
                        is_primary=(sid == resolved_primary_id),
                        created_by=actor_ctx.user_id or None,
                    )
                )
            await db.flush()

        if is_demotion or is_scope_shrink:
            await self.kill_user_sessions(db, user)
        else:
            user.authz_version = int(getattr(user, "authz_version", 1) or 1) + 1

        after_snapshot = {
            "role_code": new_role.code,
            "store_scope": normalized_scope,
            "store_ids": sorted(normalized_store_ids),
            "primary_store_id": resolved_primary_id,
            "needs_scope_review": bool(user.needs_scope_review),
            "assignment_note": user.assignment_note,
        }
        await self.record_rbac_audit(
            db,
            actor_ctx=actor_ctx,
            target_type="USER",
            target_id=str(user.id),
            target_label=user.username,
            action="USER_STORES_UPDATED",
            before_json=before_snapshot,
            after_json=after_snapshot,
            reason=reason,
            ip_address=ip_address,
            user_agent=user_agent,
        )
        await db.commit()
        refreshed = (
            await db.execute(
                select(User)
                .options(selectinload(User.store), selectinload(User.rbac_role), selectinload(User.assigned_stores))
                .where(User.id == user.id)
            )
        ).scalar_one()
        return refreshed

    async def bulk_assign_stores(
        self,
        db: AsyncSession,
        *,
        actor_ctx: EffectiveAuthContext,
        user_ids: List[str],
        store_scope: str,
        store_ids: List[str],
        primary_store_id: Optional[str] = None,
        clear_scope_review: bool = True,
        reason: Optional[str] = None,
        ip_address: Optional[str] = None,
        user_agent: Optional[str] = None,
    ) -> Dict[str, Any]:
        """
        Invariant 4: Bulk assign stores (strictly SELECTED_STORES + store-level roles only).
        Validates Strict Dominance across the ENTIRE batch before mutating any row.
        """
        if not user_ids:
            raise BadRequestError("Danh sách user_ids không được để trống.")
        normalized_scope = str(store_scope or "").strip().upper()
        if normalized_scope != "SELECTED_STORES":
            raise BadRequestError(
                "Gán chi nhánh hàng loạt chỉ hỗ trợ store_scope='SELECTED_STORES' (cấm gán ALL_STORES hàng loạt)."
            )

        store_map = await self._resolve_valid_stores(db, store_ids)
        normalized_store_ids = list(
            dict.fromkeys(str(store_map[str(k).strip()].id) for k in store_ids if str(k or "").strip())
        )
        if len(normalized_store_ids) < 1:
            raise BadRequestError("Phải chọn ít nhất 1 chi nhánh hợp lệ.")
        self._validate_store_count(normalized_store_ids)

        resolved_primary_id: Optional[str] = None
        if primary_store_id:
            pmap = await self._resolve_valid_stores(db, [primary_store_id])
            cand_id = str(pmap[str(primary_store_id).strip()].id)
            if cand_id not in normalized_store_ids:
                raise BadRequestError("Chi nhánh chính phải nằm trong store_ids.")
            resolved_primary_id = cand_id
        else:
            resolved_primary_id = normalized_store_ids[0]

        await ensure_rbac_seeded(db)
        unique_uids = list(dict.fromkeys(str(uid).strip() for uid in user_ids if str(uid or "").strip()))
        target_users = list(
            (
                await db.execute(
                    select(User)
                    .options(
                        selectinload(User.store),
                        selectinload(User.rbac_role),
                        selectinload(User.assigned_stores),
                    )
                    .where(User.id.in_(unique_uids))
                    .order_by(User.id.asc())
                    .with_for_update()
                )
            )
            .scalars()
            .all()
        )
        by_uid = {str(u.id): u for u in target_users}
        missing_uids = [uid for uid in unique_uids if uid not in by_uid]
        if missing_uids:
            raise NotFoundError("User", missing_uids[0])

        # Validate entire batch BEFORE mutating any row
        prepared: List[Tuple[User, EffectiveAuthContext, Role]] = []
        for uid in unique_uids:
            u = by_uid[uid]
            t_ctx = await self.resolve_context(u, db)
            if t_ctx.role_code not in STORE_LEVEL_ROLE_CODES:
                raise BadRequestError(
                    f"Tài khoản '{u.username}' có vai trò '{t_ctx.role_code}', không thuộc nhóm vai trò cấp chi nhánh "
                    f"({', '.join(sorted(STORE_LEVEL_ROLE_CODES))})."
                )
            role_obj, role_perms = await self._load_role_and_perms(db, t_ctx.role_code)
            await self.assert_actor_can_mutate_user(
                db,
                actor_ctx,
                t_ctx,
                new_role=role_obj,
                new_role_perms=role_perms,
                new_store_scope="SELECTED_STORES",
                new_store_ids=normalized_store_ids,
            )
            prepared.append((u, t_ctx, role_obj))

        # Apply atomically
        updated_usernames: List[str] = []
        new_store_set = set(normalized_store_ids)
        for u, t_ctx, role_obj in prepared:
            old_stores = set(t_ctx.allowed_store_ids)
            is_shrink = bool(old_stores - new_store_set)
            if u.role_id is None:
                u.role_id = role_obj.id
            u.store_scope = "SELECTED_STORES"
            u.store_id = resolved_primary_id
            if clear_scope_review:
                u.needs_scope_review = False

            await db.execute(delete(UserStore).where(UserStore.user_id == u.id))
            await db.flush()
            db.expire(u, ["assigned_stores"])
            for sid in normalized_store_ids:
                db.add(
                    UserStore(
                        user_id=u.id,
                        store_id=sid,
                        is_primary=(sid == resolved_primary_id),
                        created_by=actor_ctx.user_id or None,
                    )
                )
            if is_shrink:
                await self.kill_user_sessions(db, u)
            else:
                u.authz_version = int(getattr(u, "authz_version", 1) or 1) + 1
            updated_usernames.append(u.username)

        await self.record_rbac_audit(
            db,
            actor_ctx=actor_ctx,
            target_type="BULK",
            target_id="BULK_ASSIGN_STORES",
            target_label=f"{len(prepared)} users",
            action="BULK_ASSIGN_STORES",
            before_json={"user_ids": unique_uids},
            after_json={
                "user_ids": unique_uids,
                "usernames": updated_usernames,
                "store_scope": "SELECTED_STORES",
                "store_ids": normalized_store_ids,
                "primary_store_id": resolved_primary_id,
            },
            reason=reason,
            ip_address=ip_address,
            user_agent=user_agent,
        )
        await db.commit()
        return {
            "updated_count": len(prepared),
            "user_ids": unique_uids,
            "usernames": updated_usernames,
            "store_ids": normalized_store_ids,
            "primary_store_id": resolved_primary_id,
        }

    async def update_role_permissions(
        self,
        db: AsyncSession,
        *,
        actor_ctx: EffectiveAuthContext,
        role_code: str,
        permissions: List[str],
        routes: Optional[Dict[str, bool]] = None,
        reason: Optional[str] = None,
        ip_address: Optional[str] = None,
        user_agent: Optional[str] = None,
    ) -> Dict[str, Any]:
        """
        Q2 Option A: SUPER_ADMIN (system.admin) only toggles non-IT-locked operational capabilities
        and web route permissions.
        - 403 ROLE_IMMUTABLE on SUPER_ADMIN
        - 403 CAPABILITY_IT_LOCKED if trying to grant/revoke system.admin, users.manage, or IT-locked routes
        - Bumps role.updated_at; Tier-2 hard session kill if any sensitive capability or route was revoked
        - Atomic RbacAuditLog
        """
        actor_ctx.require_permission("system.admin")
        await ensure_rbac_seeded(db)

        code_upper = role_code.strip().upper()
        role_row = (
            await db.execute(
                select(Role)
                .options(
                    selectinload(Role.permissions),
                    selectinload(Role.route_permissions),
                )
                .where(Role.code == code_upper)
                .with_for_update()
            )
        ).scalar_one_or_none()
        if role_row is None:
            raise NotFoundError("Role", code_upper)

        if role_row.is_immutable or role_row.code == "SUPER_ADMIN":
            err = ForbiddenError("Vai trò SUPER_ADMIN bị khóa cứng (is_immutable=True), không thể chỉnh sửa.")
            err.error_code = "ROLE_IMMUTABLE"
            raise err

        requested_set: Set[str] = {str(p).strip() for p in permissions if str(p or "").strip()}
        unknown = sorted(requested_set - ALL_CAPABILITY_KEYS)
        if unknown:
            raise BadRequestError(f"Mã quyền không hợp lệ: {', '.join(unknown)}.")

        current_direct_set = {rp.permission_key for rp in (role_row.permissions or [])}
        # Enforce IT-locked capabilities cannot be granted or revoked via API/UI
        for locked_key in IT_LOCKED_CAPABILITIES:
            if (locked_key in requested_set) != (locked_key in current_direct_set):
                err = ForbiddenError(
                    f"Quyền '{locked_key}' bị khóa cứng ở cấp quản trị IT (is_it_locked=True), không thể bật/tắt."
                )
                err.error_code = "CAPABILITY_IT_LOCKED"
                raise err

        # Keep implied parent consistency if needed, while storing exact canonical keys
        new_effective = expand_implied_permissions(requested_set)
        old_effective = expand_implied_permissions(current_direct_set)
        revoked_keys = old_effective - new_effective
        revoked_sensitive = sorted(revoked_keys & SENSITIVE_CAPABILITIES)

        old_route_map = {
            str(rr.route_key): bool(rr.is_allowed)
            for rr in (role_row.route_permissions or [])
        }
        old_effective_routes, _ = compute_effective_routes(
            role_code=role_row.code,
            effective_active=bool(role_row.is_active),
            store_scope="ALL_STORES",
            base_permissions=old_effective,
            role_route_map=old_route_map,
        )

        new_route_map: Dict[str, bool] = dict(old_route_map)
        if routes is not None:
            unknown_routes = sorted(set(routes.keys()) - ALL_ROUTE_KEYS)
            if unknown_routes:
                raise BadRequestError(f"Mã trang/route không hợp lệ: {', '.join(unknown_routes)}.")
            has_sys_admin = "system.admin" in new_effective
            cleaned_routes: Dict[str, bool] = {}
            for rk, allow_flag in routes.items():
                is_allow = bool(allow_flag)
                if rk in IT_LOCKED_ROUTES and is_allow and not has_sys_admin:
                    err = ForbiddenError(
                        f"Trang '{rk}' bị khóa ở cấp quản trị IT (system.admin), không thể cấp cho vai trò {role_row.code}."
                    )
                    err.error_code = "CAPABILITY_IT_LOCKED"
                    raise err
                cleaned_routes[rk] = is_allow
            new_route_map = cleaned_routes

        new_effective_routes, _ = compute_effective_routes(
            role_code=role_row.code,
            effective_active=bool(role_row.is_active),
            store_scope="ALL_STORES",
            base_permissions=new_effective,
            role_route_map=new_route_map,
        )
        revoked_routes = sorted(old_effective_routes - new_effective_routes)

        now_utc = datetime.now(timezone.utc)
        await db.execute(delete(RolePermission).where(RolePermission.role_id == role_row.id))
        await db.flush()
        for pk in sorted(requested_set):
            db.add(RolePermission(role_id=role_row.id, permission_key=pk, created_at=now_utc))

        if routes is not None:
            await db.execute(
                delete(RoleRoutePermission).where(RoleRoutePermission.role_id == role_row.id)
            )
            await db.flush()
            for rk in sorted(new_route_map.keys()):
                db.add(
                    RoleRoutePermission(
                        role_id=role_row.id,
                        route_key=rk,
                        is_allowed=bool(new_route_map[rk]),
                        updated_at=now_utc,
                    )
                )

        role_row.updated_at = now_utc

        killed_users_count = 0
        if revoked_sensitive or revoked_routes:
            killed_users_count = await self.bulk_kill_role_sessions(db, role_row.id, now=now_utc)

        await self.record_rbac_audit(
            db,
            actor_ctx=actor_ctx,
            target_type="ROLE",
            target_id=str(role_row.id),
            target_label=role_row.code,
            action="ROLE_PERMISSIONS_UPDATED",
            before_json={
                "permissions": sorted(current_direct_set),
                "effective": sorted(old_effective),
                "routes": old_route_map,
                "effective_routes": sorted(old_effective_routes),
            },
            after_json={
                "permissions": sorted(requested_set),
                "effective": sorted(new_effective),
                "routes": new_route_map,
                "effective_routes": sorted(new_effective_routes),
                "revoked_sensitive": revoked_sensitive,
                "revoked_routes": revoked_routes,
                "sessions_killed": killed_users_count,
            },
            reason=reason,
            ip_address=ip_address,
            user_agent=user_agent,
        )
        await db.commit()
        return {
            "role_code": role_row.code,
            "permissions": sorted(requested_set),
            "effective_permissions": sorted(new_effective),
            "route_overrides": new_route_map,
            "effective_routes": sorted(new_effective_routes),
            "revoked_sensitive": revoked_sensitive,
            "revoked_routes": revoked_routes,
            "sessions_killed": killed_users_count,
            "updated_at": now_utc.isoformat(),
        }

    async def update_role_routes(
        self,
        db: AsyncSession,
        *,
        actor_ctx: EffectiveAuthContext,
        role_code: str,
        routes: Dict[str, bool],
        reason: Optional[str] = None,
        ip_address: Optional[str] = None,
        user_agent: Optional[str] = None,
    ) -> Dict[str, Any]:
        """Update explicit web route permissions for a Role without modifying its capability list."""
        actor_ctx.require_permission("system.admin")
        await ensure_rbac_seeded(db)

        code_upper = role_code.strip().upper()
        role_row = (
            await db.execute(
                select(Role)
                .options(selectinload(Role.permissions))
                .where(Role.code == code_upper)
            )
        ).scalar_one_or_none()
        if role_row is None:
            raise NotFoundError("Role", code_upper)
        current_perms = sorted({rp.permission_key for rp in (role_row.permissions or [])})
        return await self.update_role_permissions(
            db,
            actor_ctx=actor_ctx,
            role_code=code_upper,
            permissions=current_perms,
            routes=routes,
            reason=reason,
            ip_address=ip_address,
            user_agent=user_agent,
        )

    async def get_user_route_overrides(
        self,
        db: AsyncSession,
        *,
        target_user_id: str,
    ) -> Dict[str, Any]:
        user = (
            await db.execute(
                select(User)
                .options(
                    selectinload(User.rbac_role).selectinload(Role.permissions),
                    selectinload(User.rbac_role).selectinload(Role.route_permissions),
                    selectinload(User.route_overrides),
                    selectinload(User.assigned_stores).selectinload(UserStore.store),
                )
                .where(User.id == target_user_id)
            )
        ).scalar_one_or_none()
        if user is None:
            raise NotFoundError("User", target_user_id)
        ctx = await self.resolve_context(user, db)
        overrides = {
            str(uo.route_key): str(uo.effect).upper()
            for uo in (user.route_overrides or [])
        }
        return {
            "user_id": str(user.id),
            "username": user.username,
            "role_code": ctx.role_code,
            "store_scope": ctx.store_scope,
            "overrides": overrides,
            "effective_routes": sorted(ctx.allowed_routes or ()),
        }

    async def update_user_route_overrides(
        self,
        db: AsyncSession,
        *,
        actor_ctx: EffectiveAuthContext,
        target_user_id: str,
        overrides: Dict[str, Optional[str]],
        reason: Optional[str] = None,
        ip_address: Optional[str] = None,
        user_agent: Optional[str] = None,
    ) -> Dict[str, Any]:
        """
        Set per-user web route overrides (`ALLOW` | `DENY` | `INHERIT`/None).
        - Requires `users.manage` and Strict Dominance (`actor.role_rank > target.role_rank`).
        - Rejects mutating SUPER_ADMIN (`403 ROLE_IMMUTABLE`).
        - Rejects `ALLOW` on IT-locked routes unless target has `system.admin` (`403 CAPABILITY_IT_LOCKED`).
        - Bumps `user.authz_version`, kills sessions if any route is newly denied, records RbacAuditLog.
        """
        actor_ctx.require_permission("users.manage")
        target_user = (
            await db.execute(
                select(User)
                .options(
                    selectinload(User.rbac_role).selectinload(Role.permissions),
                    selectinload(User.rbac_role).selectinload(Role.route_permissions),
                    selectinload(User.route_overrides),
                    selectinload(User.assigned_stores).selectinload(UserStore.store),
                )
                .where(User.id == target_user_id)
                .with_for_update()
            )
        ).scalar_one_or_none()
        if target_user is None:
            raise NotFoundError("User", target_user_id)

        target_ctx_before = await self.resolve_context(target_user, db)
        if target_ctx_before.role_code == "SUPER_ADMIN":
            err = ForbiddenError("Không thể ghi đè route riêng cho tài khoản SUPER_ADMIN.")
            err.error_code = "ROLE_IMMUTABLE"
            raise err

        if not actor_ctx.can("system.admin") and actor_ctx.role_rank <= target_ctx_before.role_rank:
            raise ForbiddenError(
                f"Không đủ thứ bậc để chỉnh sửa phân quyền route cho tài khoản có vai trò ngang hoặc cao hơn ({target_ctx_before.role_code})."
            )

        unknown_routes = sorted(set(overrides.keys()) - ALL_ROUTE_KEYS)
        if unknown_routes:
            raise BadRequestError(f"Mã trang/route không hợp lệ: {', '.join(unknown_routes)}.")

        has_sys_admin = "system.admin" in target_ctx_before.permissions

        cleaned_overrides: Dict[str, str] = {}
        for rk, raw_eff in overrides.items():
            eff = str(raw_eff or "").strip().upper()
            if not eff or eff == "INHERIT":
                continue
            if eff not in VALID_ROUTE_OVERRIDE_EFFECTS:
                raise BadRequestError(
                    f"Trạng thái ghi đè '{raw_eff}' cho route '{rk}' không hợp lệ (chỉ nhận ALLOW, DENY hoặc INHERIT)."
                )
            if eff == "ALLOW" and rk in IT_LOCKED_ROUTES and not has_sys_admin:
                err = ForbiddenError(
                    f"Trang '{rk}' bị khóa ở cấp quản trị IT (system.admin), không thể mở riêng cho tài khoản '{target_user.username}'."
                )
                err.error_code = "CAPABILITY_IT_LOCKED"
                raise err
            cleaned_overrides[rk] = eff

        before_map = {
            str(uo.route_key): str(uo.effect).upper()
            for uo in (
                await db.execute(
                    select(UserRouteOverride).where(UserRouteOverride.user_id == target_user.id)
                )
            ).scalars().all()
        }

        now_utc = datetime.now(timezone.utc)
        await db.execute(
            delete(UserRouteOverride).where(UserRouteOverride.user_id == target_user.id)
        )
        await db.flush()
        for rk, eff in sorted(cleaned_overrides.items()):
            db.add(
                UserRouteOverride(
                    user_id=str(target_user.id),
                    route_key=rk,
                    effect=eff,
                    updated_at=now_utc,
                    updated_by=actor_ctx.user_id,
                )
            )

        target_user.authz_version = int(getattr(target_user, "authz_version", 1) or 1) + 1
        target_user.updated_at = now_utc

        # Reload overrides & evaluate whether any previously accessible route was revoked
        await db.flush()
        await db.refresh(target_user, attribute_names=["route_overrides"])
        target_ctx_after = await self.resolve_context(target_user, db)

        before_routes = set(target_ctx_before.allowed_routes or ())
        after_routes = set(target_ctx_after.allowed_routes or ())
        revoked_routes = sorted(before_routes - after_routes)
        if revoked_routes:
            await self.kill_user_sessions(db, target_user, now=now_utc)

        await self.record_rbac_audit(
            db,
            actor_ctx=actor_ctx,
            target_type="USER",
            target_id=str(target_user.id),
            target_label=target_user.username,
            action="USER_ROUTE_OVERRIDES_UPDATED",
            before_json={
                "overrides": before_map,
                "effective_routes": sorted(before_routes),
            },
            after_json={
                "overrides": cleaned_overrides,
                "effective_routes": sorted(after_routes),
                "revoked_routes": revoked_routes,
            },
            reason=reason,
            ip_address=ip_address,
            user_agent=user_agent,
        )
        await db.commit()
        return {
            "user_id": str(target_user.id),
            "username": target_user.username,
            "overrides": cleaned_overrides,
            "effective_routes": sorted(after_routes),
            "revoked_routes": revoked_routes,
            "authz_version": target_user.authz_version,
            "updated_at": now_utc.isoformat(),
        }

    # ==========================================================================
    # Read Helpers for /api/v1/users/* (Summary, Roles Matrix, Audit Logs)
    # ==========================================================================

    async def list_roles_with_permissions(self, db: AsyncSession) -> Dict[str, Any]:
        await ensure_rbac_seeded(db)
        roles = (
            await db.execute(
                select(Role)
                .options(
                    selectinload(Role.permissions),
                    selectinload(Role.route_permissions),
                )
                .order_by(Role.role_rank.desc(), Role.code.asc())
            )
        ).scalars().all()

        counts_res = await db.execute(
            select(User.role_id, func.count(User.id))
            .where(User.is_active.is_(True), User.portal_disabled.is_(False))
            .group_by(User.role_id)
        )
        user_counts = {str(rid): int(cnt or 0) for rid, cnt in counts_res.all() if rid}

        role_items = []
        for r in roles:
            direct = sorted({rp.permission_key for rp in (r.permissions or [])})
            effective = sorted(expand_implied_permissions(direct))
            route_overrides = {
                str(rr.route_key): bool(rr.is_allowed)
                for rr in (r.route_permissions or [])
                if getattr(rr, "route_key", None)
            }
            eff_routes, _ = compute_effective_routes(
                role_code=r.code,
                effective_active=True,
                store_scope="ALL_STORES",
                base_permissions=frozenset(effective),
                role_route_map=route_overrides,
            )
            role_items.append(
                {
                    "id": str(r.id),
                    "code": r.code,
                    "name_vi": r.name_vi,
                    "description_vi": r.description_vi,
                    "role_rank": int(r.role_rank),
                    "allowed_scopes": list(r.allowed_scopes or []),
                    "is_system": bool(r.is_system),
                    "is_immutable": bool(r.is_immutable),
                    "is_active": bool(r.is_active),
                    "default_route": r.default_route,
                    "permissions": direct,
                    "effective_permissions": effective,
                    "route_overrides": route_overrides,
                    "effective_routes": sorted(eff_routes),
                    "active_users_count": user_counts.get(str(r.id), 0),
                    "updated_at": r.updated_at.isoformat() if r.updated_at else None,
                }
            )

        capabilities = [
            {
                "key": c.key,
                "label_vi": c.label_vi,
                "domain": c.domain,
                "domain_label_vi": c.domain_label_vi,
                "scope_mode": c.scope_mode.value,
                "implies": list(c.implies),
                "is_it_locked": c.is_it_locked,
                "is_sensitive": c.is_sensitive,
            }
            for c in CAPABILITY_MAP.values()
        ]
        routes_meta = [
            {
                "key": rt.key,
                "path": rt.path,
                "label_vi": rt.label_vi,
                "description_vi": rt.description_vi,
                "group": rt.group,
                "group_label_vi": rt.group_label_vi,
                "default_cap": rt.default_cap,
                "is_it_locked": rt.is_it_locked,
            }
            for rt in WEB_ROUTES
        ]
        return {"roles": role_items, "capabilities": capabilities, "routes": routes_meta}

    async def get_users_summary(self, db: AsyncSession) -> Dict[str, int]:
        total = int((await db.execute(select(func.count(User.id)))).scalar() or 0)
        active = int(
            (
                await db.execute(
                    select(func.count(User.id)).where(
                        User.is_active.is_(True), User.portal_disabled.is_(False)
                    )
                )
            ).scalar()
            or 0
        )
        poppies_synced = int(
            (
                await db.execute(
                    select(func.count(User.id)).where(User.auth_source == "POPPIES_SYNCED")
                )
            ).scalar()
            or 0
        )
        unassigned = int(
            (
                await db.execute(
                    select(func.count(User.id)).where(User.store_scope == "UNASSIGNED")
                )
            ).scalar()
            or 0
        )
        needs_scope_review = int(
            (
                await db.execute(
                    select(func.count(User.id)).where(User.needs_scope_review.is_(True))
                )
            ).scalar()
            or 0
        )
        portal_disabled = int(
            (
                await db.execute(
                    select(func.count(User.id)).where(User.portal_disabled.is_(True))
                )
            ).scalar()
            or 0
        )
        return {
            "total_users": total,
            "active_users": active,
            "poppies_synced_users": poppies_synced,
            "unassigned_users": unassigned,
            "needs_scope_review_users": needs_scope_review,
            "portal_disabled_users": portal_disabled,
        }

    async def list_rbac_audit_logs(
        self,
        db: AsyncSession,
        *,
        target_type: Optional[str] = None,
        action: Optional[str] = None,
        search: Optional[str] = None,
        page: int = 1,
        page_size: int = 50,
    ) -> Tuple[List[RbacAuditLog], int]:
        filters = []
        if target_type and target_type.strip():
            filters.append(RbacAuditLog.target_type == target_type.strip().upper())
        if action and action.strip():
            filters.append(RbacAuditLog.action == action.strip().upper())
        if search and search.strip():
            kw = f"%{search.strip()}%"
            filters.append(
                or_(
                    RbacAuditLog.actor_username.ilike(kw),
                    RbacAuditLog.target_label.ilike(kw),
                    RbacAuditLog.action.ilike(kw),
                    RbacAuditLog.reason.ilike(kw),
                )
            )
        count_stmt = select(func.count(RbacAuditLog.id))
        list_stmt = select(RbacAuditLog).order_by(desc(RbacAuditLog.created_at))
        if filters:
            count_stmt = count_stmt.where(*filters)
            list_stmt = list_stmt.where(*filters)
        total = int((await db.execute(count_stmt)).scalar() or 0)
        rows = list(
            (await db.execute(list_stmt.offset((page - 1) * page_size).limit(page_size)))
            .scalars()
            .all()
        )
        return rows, total

    async def export_rbac_audit_logs_csv(
        self,
        db: AsyncSession,
        *,
        target_type: Optional[str] = None,
        action: Optional[str] = None,
        search: Optional[str] = None,
    ) -> str:
        rows, _ = await self.list_rbac_audit_logs(
            db,
            target_type=target_type,
            action=action,
            search=search,
            page=1,
            page_size=2000,
        )
        out = io.StringIO()
        out.write("\ufeff")
        writer = csv.writer(out, delimiter=",", quoting=csv.QUOTE_MINIMAL)
        writer.writerow(
            [
                "Thời Gian (UTC)",
                "Người Thực Hiện",
                "Loại Đối Tượng",
                "ID Đối Tượng",
                "Nhãn Đối Tượng",
                "Hành Động",
                "Trước Thay Đổi",
                "Sau Thay Đổi",
                "Lý Do",
                "IP",
            ]
        )
        for r in rows:
            writer.writerow(
                [
                    r.created_at.isoformat() if r.created_at else "",
                    r.actor_username or "",
                    r.target_type,
                    r.target_id,
                    r.target_label or "",
                    r.action,
                    json.dumps(r.before_json, ensure_ascii=False) if r.before_json else "",
                    json.dumps(r.after_json, ensure_ascii=False) if r.after_json else "",
                    r.reason or "",
                    r.ip_address or "",
                ]
            )
        return out.getvalue()

    # ==========================================================================
    # 2-Tier Shadow Mode Diff Logger (Fail-Open)
    # ==========================================================================

    @staticmethod
    def evaluate_shadow_diff(
        *,
        path: str,
        method: str,
        ctx: EffectiveAuthContext,
        required_caps: Tuple[str, ...],
        require_all: bool,
        v1_allow: bool,
        v2_allow: bool,
        v1_stores: Optional[Sequence[str]] = None,
        v2_stores: Optional[Sequence[str]] = None,
    ) -> None:
        """Compare Tier A (Access) and Tier B (Store Scope) in fail-open try/except, writing JSONL diffs."""
        try:
            v1_s = sorted(str(s) for s in (v1_stores or [])) if v1_stores is not None else None
            v2_s = sorted(str(s) for s in (v2_stores or [])) if v2_stores is not None else None
            access_mismatch = v1_allow != v2_allow
            scope_mismatch = v1_s is not None and v2_s is not None and v1_s != v2_s
            if not access_mismatch and not scope_mismatch:
                return

            log_path = Path(
                str(
                    getattr(get_settings(), "RBAC_SHADOW_DIFF_LOG_PATH", "./data/rbac_shadow_diffs.jsonl")
                    or "./data/rbac_shadow_diffs.jsonl"
                )
            )
            log_path.parent.mkdir(parents=True, exist_ok=True)
            record = {
                "timestamp": datetime.now(timezone.utc).isoformat(),
                "method": method,
                "path": path,
                "user_id": ctx.user_id,
                "username": ctx.username,
                "role_code": ctx.role_code,
                "store_scope": ctx.store_scope,
                "required_caps": list(required_caps),
                "require_all": require_all,
                "v1_allow": v1_allow,
                "v2_allow": v2_allow,
                "v1_stores": v1_s,
                "v2_stores": v2_s,
            }
            with log_path.open("a", encoding="utf-8") as fh:
                fh.write(json.dumps(record, ensure_ascii=False) + "\n")
        except Exception as ex:
            logger.debug("Shadow mode diff logging failed (fail-open): %s", ex)


authz_service = AuthZService()
