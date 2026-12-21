import hmac
import ipaddress
import math
import time
from collections import deque
from typing import TYPE_CHECKING, Callable, Deque, Dict, List, Optional, Tuple
from urllib.parse import urlparse

from fastapi import Depends, Request
from fastapi.security import OAuth2PasswordBearer
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.config import get_settings
from app.core.database import get_db
from app.core.exceptions import AppException, ForbiddenError, UnauthorizedError
from app.core.security import decode_token
from app.models.user import User, UserRole
from app.services.authz_service import EffectiveAuthContext, authz_service

if TYPE_CHECKING:
    from app.models.store import Store

settings = get_settings()

# OAuth2 scheme configured to point to /api/v1/auth/login or token
oauth2_scheme = OAuth2PasswordBearer(
    tokenUrl="/api/v1/auth/token",
    auto_error=False,
)


def _is_trusted_proxy(ip_str: Optional[str]) -> bool:
    """Check whether the direct peer IP belongs to a configured trusted reverse proxy."""
    if not ip_str:
        return False
    try:
        peer_ip = ipaddress.ip_address(ip_str)
        for cidr in settings.TRUSTED_PROXY_CIDRS:
            if peer_ip in ipaddress.ip_network(cidr, strict=False):
                return True
    except ValueError:
        return False
    return False


def get_client_ip_and_ua(request: Request) -> Tuple[Optional[str], Optional[str]]:
    """Extract real client IP (only trusting X-Forwarded-For from trusted proxies) and User-Agent."""
    peer_ip = request.client.host if request.client else None
    ip = peer_ip

    if _is_trusted_proxy(peer_ip):
        x_forwarded_for = request.headers.get("x-forwarded-for")
        if x_forwarded_for:
            parts = [p.strip() for p in x_forwarded_for.split(",") if p.strip()]
            valid_parts: List[str] = []
            for candidate in parts:
                try:
                    ipaddress.ip_address(candidate)
                    valid_parts.append(candidate)
                except ValueError:
                    continue
            for candidate in reversed(valid_parts):
                if not _is_trusted_proxy(candidate):
                    ip = candidate
                    break
            else:
                if valid_parts:
                    ip = valid_parts[0]

    user_agent = request.headers.get("user-agent")
    return ip, user_agent


_CSRF_UNSAFE_METHODS = {"POST", "PUT", "PATCH", "DELETE"}


def _validate_cookie_csrf(request: Request) -> None:
    """Validate Origin or Referer on state-changing requests authenticated via cookie."""
    origin_or_referer = request.headers.get("origin") or request.headers.get("referer")
    if not origin_or_referer:
        raise ForbiddenError("Yêu cầu không hợp lệ: thiếu Origin/Referer cho xác thực bằng cookie.")

    parsed = urlparse(origin_or_referer.strip())
    if parsed.scheme not in ("http", "https") or not parsed.netloc:
        raise ForbiddenError("Yêu cầu không hợp lệ: Origin/Referer không đúng định dạng.")

    candidate_origin = f"{parsed.scheme.lower()}://{parsed.netloc.lower()}"

    for allowed in settings.ALLOWED_ORIGINS:
        allowed_clean = (allowed or "").strip().rstrip("/").lower()
        if not allowed_clean:
            continue
        if candidate_origin == allowed_clean:
            return

    if settings.ENVIRONMENT.lower() != "production" and request.url.scheme and request.url.netloc:
        request_origin = f"{request.url.scheme.lower()}://{request.url.netloc.lower()}"
        if candidate_origin == request_origin:
            return

    raise ForbiddenError("Yêu cầu bị từ chối do Origin/Referer không nằm trong danh sách cho phép.")


async def get_current_user(
    request: Request,
    token: Optional[str] = Depends(oauth2_scheme),
    db: AsyncSession = Depends(get_db),
) -> User:
    """
    FastAPI dependency that validates the Bearer token (or HttpOnly cookie) and returns the current authenticated User.
    Raises 401 UnauthorizedError if token is missing, invalid, expired, or user is disabled.
    """
    cookie_token = request.cookies.get("naman_access_token")
    effective_token = token or cookie_token
    if not effective_token:
        raise UnauthorizedError("Yêu cầu cần có Bearer Access Token trong tiêu đề Authorization.")

    if not token and cookie_token and request.method.upper() in _CSRF_UNSAFE_METHODS:
        _validate_cookie_csrf(request)

    payload = decode_token(effective_token)
    token_type = payload.get("type")
    if token_type != "access":
        raise UnauthorizedError("Token cung cấp không phải là Access Token hợp lệ.")

    user_id = payload.get("sub")
    if not user_id:
        raise UnauthorizedError("Payload token không chứa thông tin nhận diện người dùng.")

    stmt = select(User).where(User.id == user_id)
    result = await db.execute(stmt)
    user = result.scalar_one_or_none()

    if not user:
        raise UnauthorizedError("Người dùng liên kết với token này không tồn tại trong hệ thống.")

    if not user.is_active:
        raise UnauthorizedError("Tài khoản người dùng đã bị vô hiệu hóa.")

    if getattr(user, "portal_disabled", False):
        raise UnauthorizedError("Tài khoản đã bị vô hiệu hóa trên cổng Portal.")

    raw_ver = payload.get("ver", 0)
    try:
        token_ver = int(0 if raw_ver is None else raw_ver)
    except (TypeError, ValueError):
        raise UnauthorizedError("Token cung cấp không hợp lệ.")
    if token_ver != int(getattr(user, "token_version", 0) or 0):
        raise UnauthorizedError("Phiên đăng nhập đã bị thu hồi. Vui lòng đăng nhập lại.")

    return user


get_current_active_user = get_current_user


async def get_auth_ctx(
    current_user: User = Depends(get_current_user),
    db: AsyncSession = Depends(get_db),
    request: Request = None,
) -> EffectiveAuthContext:
    """Resolve and cache EffectiveAuthContext on request.state, setting X-Authz-Version."""
    req_obj = request if isinstance(request, Request) else None
    db_obj = db if isinstance(db, AsyncSession) else None
    cur_uid = str(getattr(current_user, "id", "") or "")
    cur_ver = int(getattr(current_user, "authz_version", None) or 1)

    if req_obj is not None:
        cached = getattr(req_obj.state, "auth_ctx", None)
        if (
            isinstance(cached, EffectiveAuthContext)
            and cached.user_id == cur_uid
            and cached.authz_version == cur_ver
        ):
            req_obj.state.authz_version = cached.x_authz_version
            return cached

    ctx = await authz_service.resolve_context(current_user, db_obj)
    if req_obj is not None:
        req_obj.state.auth_ctx = ctx
        req_obj.state.authz_version = ctx.x_authz_version
    return ctx


def _evaluate_caps(ctx: EffectiveAuthContext, caps: Tuple[str, ...], require_all: bool) -> bool:
    if not ctx.is_active or ctx.portal_disabled:
        return False
    if not caps:
        return True
    if require_all:
        return all(ctx.can(c) for c in caps)
    return any(ctx.can(c) for c in caps)


class PermissionDependency:
    """FastAPI dependency enforcing RBAC v2 capabilities, GLOBAL_ONLY scope, and Shadow Mode."""

    def __init__(
        self,
        *caps: str,
        require_all: bool = False,
        v1_checker: Optional[Callable[[User], bool]] = None,
    ) -> None:
        self.required_caps: Tuple[str, ...] = tuple(caps)
        self.require_all: bool = require_all
        self.v1_checker = v1_checker

    async def __call__(
        self,
        current_user: User = Depends(get_current_user),
        db: AsyncSession = Depends(get_db),
        request: Request = None,
    ) -> EffectiveAuthContext:
        req_obj = request if isinstance(request, Request) else None
        ctx = await get_auth_ctx(request=req_obj, current_user=current_user, db=db)  # type: ignore[arg-type]

        v2_allow = _evaluate_caps(ctx, self.required_caps, self.require_all)
        mode = str(getattr(get_settings(), "RBAC_ENFORCEMENT_MODE", "enforce") or "enforce").lower()

        if mode == "enforce":
            if not v2_allow:
                raise ForbiddenError(
                    f"Tài khoản '{ctx.username}' không có quyền hạn cần thiết để thực hiện thao tác này."
                )
            return ctx

        v1_allow = self.v1_checker(current_user) if self.v1_checker is not None else v2_allow
        if mode == "shadow":
            authz_service.evaluate_shadow_diff(
                path=str(req_obj.url.path) if req_obj is not None else "",
                method=str(req_obj.method) if req_obj is not None else "GET",
                ctx=ctx,
                required_caps=self.required_caps,
                require_all=self.require_all,
                v1_allow=v1_allow,
                v2_allow=v2_allow,
            )

        if not v1_allow:
            raise ForbiddenError(
                f"Tài khoản '{ctx.username}' không có quyền hạn cần thiết để thực hiện thao tác này."
            )
        return ctx


def require_permission(
    *caps: str,
    require_all: bool = False,
    v1_checker: Optional[Callable[[User], bool]] = None,
) -> PermissionDependency:
    """Factory returning an RBAC v2 capability dependency."""
    return PermissionDependency(*caps, require_all=require_all, v1_checker=v1_checker)


class _CompatUserGuard:
    """
    Compatibility guard returning `User` for routes/tests overriding `require_*` or calling
    `await guard(user)` directly, while enforcing RBAC v2 capabilities underneath.
    """

    def __init__(
        self,
        *caps: str,
        require_all: bool = False,
        predicate: Optional[Callable[[EffectiveAuthContext], bool]] = None,
        v1_checker: Optional[Callable[[User], bool]] = None,
        error_message: str = "Bạn không có quyền thực hiện thao tác này.",
    ) -> None:
        self.required_caps: Tuple[str, ...] = tuple(caps)
        self.require_all: bool = require_all
        self.predicate = predicate
        self.v1_checker = v1_checker
        self.error_message = error_message

    async def __call__(
        self,
        current_user: User = Depends(get_current_user),
        db: AsyncSession = Depends(get_db),
        request: Request = None,
    ) -> User:
        req_obj = request if isinstance(request, Request) else None
        db_obj = db if isinstance(db, AsyncSession) else None
        ctx = await get_auth_ctx(request=req_obj, current_user=current_user, db=db_obj)  # type: ignore[arg-type]

        if self.predicate is not None:
            v2_allow = bool(ctx.is_active and not ctx.portal_disabled and self.predicate(ctx))
        else:
            v2_allow = _evaluate_caps(ctx, self.required_caps, self.require_all)

        mode = str(getattr(get_settings(), "RBAC_ENFORCEMENT_MODE", "enforce") or "enforce").lower()
        if mode == "enforce":
            if not v2_allow:
                raise ForbiddenError(self.error_message)
            return current_user

        v1_allow = self.v1_checker(current_user) if self.v1_checker is not None else v2_allow
        if mode == "shadow":
            authz_service.evaluate_shadow_diff(
                path=str(req_obj.url.path) if req_obj is not None else "",
                method=str(req_obj.method) if req_obj is not None else "GET",
                ctx=ctx,
                required_caps=self.required_caps,
                require_all=self.require_all,
                v1_allow=v1_allow,
                v2_allow=v2_allow,
            )

        if not v1_allow:
            raise ForbiddenError(self.error_message)
        return current_user


class RoleChecker:
    """Legacy RoleChecker backed by RBAC v2 EffectiveAuthContext (no raw is_superuser bypass)."""

    def __init__(self, allowed_roles: List[UserRole]):
        self.allowed_roles = [r.value for r in allowed_roles]

    async def __call__(
        self,
        current_user: User = Depends(get_current_user),
        db: AsyncSession = Depends(get_db),
        request: Request = None,
    ) -> User:
        req_obj = request if isinstance(request, Request) else None
        db_obj = db if isinstance(db, AsyncSession) else None
        ctx = await get_auth_ctx(request=req_obj, current_user=current_user, db=db_obj)  # type: ignore[arg-type]
        if ctx.role_code == "SUPER_ADMIN":
            return current_user
        role_val = current_user.role.value if hasattr(current_user.role, "value") else str(current_user.role)
        if role_val not in self.allowed_roles:
            raise ForbiddenError(
                f"Tài khoản '{current_user.username}' không có quyền hạn cần thiết để thực hiện thao tác này."
            )
        return current_user


def require_roles(*roles: UserRole) -> RoleChecker:
    """Factory helper to enforce one or more roles."""
    return RoleChecker(list(roles))


# RBAC v2 capability-backed guards (preserving symbol names & User return type for test overrides)
def _legacy_role_value(user: User) -> str:
    raw = getattr(user, "role", "")
    return raw.value if isinstance(raw, UserRole) else str(raw or "")


require_super_admin = _CompatUserGuard(
    "system.admin",
    v1_checker=lambda u: bool(
        getattr(u, "is_active", True) is True
        and (
            getattr(u, "is_superuser", False) is True
            or _legacy_role_value(u) == UserRole.SUPER_ADMIN.value
        )
    ),
    error_message="Thao tác này chỉ dành cho Quản trị viên hệ thống (SUPER_ADMIN).",
)
require_store_manager = _CompatUserGuard(
    "catalog.manage",
    "inventory.poppies_sync",
    "reports.view_financial",
    predicate=lambda ctx: (
        ctx.can("catalog.manage")
        or ctx.can("inventory.poppies_sync")
        or (ctx.role_code in ("STORE_MANAGER", "CLUSTER_MANAGER") and ctx.can("inventory.update_stock"))
    ),
    v1_checker=lambda u: bool(
        getattr(u, "is_active", True) is True
        and (
            getattr(u, "is_superuser", False) is True
            or _legacy_role_value(u) in (UserRole.SUPER_ADMIN.value, UserRole.STORE_MANAGER.value)
        )
    ),
    error_message="Thao tác này yêu cầu quyền Quản lý cửa hàng hoặc Quản trị viên.",
)
require_head_office_manager = _CompatUserGuard(
    "catalog.manage",
    "users.manage",
    "system.admin",
    predicate=lambda ctx: (
        ctx.store_scope == "ALL_STORES"
        and (ctx.can("catalog.manage") or ctx.can("users.manage") or ctx.can("system.admin"))
    ),
    v1_checker=lambda u: bool(
        getattr(u, "is_active", True) is True
        and (
            getattr(u, "is_superuser", False) is True
            or (
                _legacy_role_value(u) == UserRole.STORE_MANAGER.value
                and not getattr(u, "store_id", None)
            )
        )
    ),
    error_message="Thao tác toàn chuỗi chỉ dành cho quản trị viên hệ thống hoặc quản lý tổng bộ (Head Office).",
)
require_financial_reader = _CompatUserGuard(
    "reports.view_financial",
    v1_checker=lambda u: bool(
        getattr(u, "is_active", True) is True
        and (
            getattr(u, "is_superuser", False) is True
            or _legacy_role_value(u)
            in (UserRole.SUPER_ADMIN.value, UserRole.STORE_MANAGER.value, UserRole.HQ_AUDITOR.value)
        )
    ),
    error_message="Bạn không có quyền truy cập dữ liệu tài chính / đối soát.",
)
require_order_dispatcher = _CompatUserGuard(
    "orders.dispatch",
    v1_checker=lambda u: bool(
        getattr(u, "is_active", True) is True
        and (
            getattr(u, "is_superuser", False) is True
            or _legacy_role_value(u) in (UserRole.SUPER_ADMIN.value, UserRole.CS.value)
            or (
                _legacy_role_value(u) == UserRole.STORE_MANAGER.value
                and not getattr(u, "store_id", None)
            )
        )
    ),
    error_message="Thao tác này yêu cầu quyền điều phối đơn hàng toàn chuỗi (orders.dispatch).",
)
require_order_operator = _CompatUserGuard(
    "orders.process",
    "orders.dispatch",
    v1_checker=lambda u: bool(
        getattr(u, "is_active", True) is True
        and (
            getattr(u, "is_superuser", False) is True
            or _legacy_role_value(u)
            in (
                UserRole.SUPER_ADMIN.value,
                UserRole.CS.value,
                UserRole.STORE_MANAGER.value,
                UserRole.STAFF.value,
            )
        )
    ),
    error_message="Bạn không có quyền xử lý hoặc điều phối đơn hàng.",
)
require_staff = _CompatUserGuard(
    "orders.process",
    "inventory.update_stock",
    v1_checker=lambda u: bool(
        getattr(u, "is_active", True) is True
        and (
            getattr(u, "is_superuser", False) is True
            or _legacy_role_value(u)
            in (UserRole.SUPER_ADMIN.value, UserRole.STORE_MANAGER.value, UserRole.STAFF.value)
        )
    ),
    error_message="Bạn không có quyền thao tác xử lý đơn hàng hoặc tồn kho chi nhánh.",
)


def is_head_office_manager_or_admin(current_user: User) -> bool:
    """True for active ALL_STORES management roles (SUPER_ADMIN / HEAD_OFFICE_MANAGER)."""
    ctx = authz_service.resolve_context_sync(current_user)
    if not ctx.is_active or ctx.portal_disabled:
        return False
    return bool(
        ctx.store_scope == "ALL_STORES"
        and (
            ctx.role_code in ("SUPER_ADMIN", "HEAD_OFFICE_MANAGER")
            or ctx.can("system.admin")
            or ctx.can("users.manage")
            or ctx.can("catalog.manage")
        )
    )


def has_cross_store_read_access(current_user: User) -> bool:
    """True for active users with ALL_STORES scope (UNASSIGNED / SELECTED_STORES return False)."""
    ctx = authz_service.resolve_context_sync(current_user)
    if not ctx.is_active or ctx.portal_disabled:
        return False
    return ctx.store_scope == "ALL_STORES"


def has_financial_global_read_access(current_user: User) -> bool:
    """True for active ALL_STORES users holding `reports.view_financial`."""
    ctx = authz_service.resolve_context_sync(current_user)
    if not ctx.is_active or ctx.portal_disabled:
        return False
    return ctx.store_scope == "ALL_STORES" and ctx.can("reports.view_financial")


def check_store_access(current_user: User, store_id: str) -> None:
    """Validate store scope against EffectiveAuthContext (fail-closed)."""
    ctx = authz_service.resolve_context_sync(current_user)
    ctx.scope_filter.assert_store_access(store_id)


async def check_store_access_by_key(
    db: AsyncSession,
    current_user: User,
    store_key: str,
) -> Optional["Store"]:
    """Resolve Store by ID or code and enforce StoreScopeFilter (fail-closed)."""
    ctx = await authz_service.resolve_context(current_user, db if isinstance(db, AsyncSession) else None)
    return await ctx.assert_store_access_by_key(db, store_key)


# ==============================================================================
# AI-POS S2S API Key Auth & Per-IP Sliding-Window Rate Limiter
# ==============================================================================

_POS_PLACEHOLDER_MARKERS = ("change_in_production", "change_me", "your_")
_POS_RATE_WINDOW_SECONDS = 60.0
_POS_MAX_TRACKED_IPS = 2000
_POS_RATE_BUCKETS: Dict[str, Deque[float]] = {}


def reset_pos_rate_limiter() -> None:
    """Clear in-memory AI-POS rate-limit buckets (for deterministic testing)."""
    _POS_RATE_BUCKETS.clear()


async def require_pos_api_key(request: Request) -> str:
    """
    Validate Server-to-Server API key from AI-POS via X-POS-API-Key (or X-API-Key alias).
    Fails closed (401) if AI_POS_API_KEY is unconfigured, placeholder, missing, or mismatched.
    """
    expected = (settings.AI_POS_API_KEY or "").strip()
    if (
        not expected
        or len(expected) < 16
        or any(marker in expected.lower() for marker in _POS_PLACEHOLDER_MARKERS)
    ):
        raise UnauthorizedError("Khóa xác thực POS API không hợp lệ hoặc chưa được cấu hình.")

    provided = (
        request.headers.get("x-pos-api-key")
        or request.headers.get("x-api-key")
        or ""
    ).strip()
    if not provided or not hmac.compare_digest(
        provided.encode("utf-8"), expected.encode("utf-8")
    ):
        raise UnauthorizedError("Khóa xác thực POS API không hợp lệ hoặc bị thiếu.")

    return "ai-pos-s2s"


async def enforce_pos_rate_limit(request: Request) -> None:
    """Enforce bounded per-IP sliding-window rate limit on AI-POS S2S endpoints."""
    limit = int(getattr(settings, "POS_API_RATE_LIMIT_PER_MINUTE", 120) or 0)
    if limit <= 0:
        return

    client_ip, _ = get_client_ip_and_ua(request)
    ip_key = client_ip or "unknown"
    now = time.monotonic()
    cutoff = now - _POS_RATE_WINDOW_SECONDS

    bucket = _POS_RATE_BUCKETS.get(ip_key)
    if bucket is None:
        if len(_POS_RATE_BUCKETS) >= _POS_MAX_TRACKED_IPS:
            stale_ips = [
                k for k, q in _POS_RATE_BUCKETS.items()
                if not q or q[-1] < cutoff
            ]
            for k in stale_ips:
                _POS_RATE_BUCKETS.pop(k, None)
            while len(_POS_RATE_BUCKETS) >= _POS_MAX_TRACKED_IPS:
                oldest_ip = next(iter(_POS_RATE_BUCKETS))
                _POS_RATE_BUCKETS.pop(oldest_ip, None)
        bucket = deque()
        _POS_RATE_BUCKETS[ip_key] = bucket

    while bucket and bucket[0] <= cutoff:
        bucket.popleft()

    if len(bucket) >= limit:
        retry_after = max(1, int(math.ceil(bucket[0] + _POS_RATE_WINDOW_SECONDS - now)))
        raise AppException(
            message="Vượt quá giới hạn tần suất truy vấn POS API. Vui lòng thử lại sau.",
            error_code="RATE_LIMIT_EXCEEDED",
            status_code=429,
            details={
                "retry_after_seconds": retry_after,
                "limit_per_minute": limit,
            },
        )

    bucket.append(now)
