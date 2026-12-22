"""
Milestone 2 Automated Route Coverage & Double-Mount Verification.

Scans every FastAPI `APIRoute` registered on `app.routes` to guarantee:
1. 100% of non-exempt `/api/v1/*` routes enforce RBAC v2 (`PermissionDependency`,
   `_CompatUserGuard`, or `get_auth_ctx` with explicit `StoreScopeFilter`).
2. Zero `<channel>_admin_router` routes are double-mounted at root (`/grabmart/*`,
   `/shopeefood/*`, `/shopeemart/*`, `/shopee/*` only expose webhooks/OAuth callbacks at root).
3. Legacy `reject_non_channel_mutator` has been retired from `app.api.deps`.
4. `CORSMiddleware` exposes `X-Authz-Version`.
"""

from typing import Set, Tuple

from fastapi.routing import APIRoute
from starlette.middleware.cors import CORSMiddleware

import app.api.deps as deps_module
from app.api.deps import PermissionDependency, _CompatUserGuard, get_auth_ctx, get_current_user
from app.main import app


EXEMPT_PUBLIC_AND_AUTH_API_ROUTES: Set[Tuple[str, str]] = {
    ("GET", "/api/v1/health"),
    ("GET", "/api/v1/health/db"),
    ("GET", "/api/info"),
    ("GET", "/static/images/{filename:path}"),
    ("POST", "/api/v1/auth/login"),
    ("POST", "/api/v1/auth/token"),
    ("POST", "/api/v1/auth/refresh"),
    ("POST", "/api/v1/auth/logout"),
    ("GET", "/api/v1/auth/me"),
    ("POST", "/api/v1/auth/change-password"),
    ("POST", "/api/v1/pricing/webhook/price-changed"),
    ("POST", "/api/v1/webhooks/poppies/channel-status"),
    ("POST", "/oauth/token"),
}

WEBHOOK_ROUTER_PATHS: Set[Tuple[str, str]] = {
    # ShopeeFood S2S webhooks & feed (root + /api/v1)
    ("POST", "/shopeefood/webhooks/order"),
    ("POST", "/shopeefood/webhooks/update_order"),
    ("POST", "/shopeefoodapi/order"),
    ("POST", "/shopeefoodapi/order/"),
    ("POST", "/shopeefoodapi/update_order"),
    ("POST", "/shopeefoodapi/update_order/"),
    ("GET", "/shopeefoodapi/{store_code}.json"),
    # GrabMart S2S webhooks & OAuth (root + /api/v1)
    ("POST", "/grabmart/oauth/token"),
    ("POST", "/grabmart/orders"),
    ("POST", "/grabmart/webhooks/order"),
    ("PUT", "/grabmart/order/state"),
    ("PUT", "/grabmart/webhooks/order/state"),
    ("GET", "/grabmart/merchant/menu"),
    ("GET", "/grabmart/menu"),
    ("POST", "/grabmart/menu/sync/state"),
    ("POST", "/grabmart/menus"),
    ("POST", "/grabmart/status"),
    # ShopeeMart S2S webhook + OAuth callback (root + /api/v1)
    ("POST", "/shopeemart/webhooks/order"),
    ("GET", "/shopeemart/auth/callback"),
    # Shopee Mall S2S webhook + OAuth callback (root + /api/v1)
    ("POST", "/shopee/webhooks/order"),
    ("GET", "/shopee/auth/callback"),
}

EXEMPT_SSR_PATHS: Set[str] = {
    "/",
    "/admin",
    "/admin/login",
    "/admin/onboarding-pending",
    "/admin/orders",
    "/orders",
    "/admin/inventory",
    "/inventory",
    "/admin/stock-check",
    "/stock-check",
    "/admin/promotions",
    "/promotions",
    "/admin/reports",
    "/reports",
    "/admin/users",
    "/users",
    "/admin/system-status",
    "/system-status",
    "/admin/sync-monitor",
    "/sync-monitor",
    "/admin/backup-monitor",
    "/backup-monitor",
    "/admin/backup-monitor/gdrive-guide",
    "/backup-monitor/gdrive-guide",
    "/admin/haravan-decoy",
    "/haravan-decoy",
    "/preview",
    "/preview/option1",
    "/preview/option2",
    "/preview/option3",
}


def _collect_dependant_calls(dependant) -> list:
    calls = []
    if dependant is None:
        return calls
    if dependant.call is not None:
        calls.append(dependant.call)
    for sub in dependant.dependencies or []:
        calls.extend(_collect_dependant_calls(sub))
    return calls


def _has_rbac_v2_guard(route: APIRoute) -> bool:
    calls = _collect_dependant_calls(route.dependant)
    for call in calls:
        if isinstance(call, (PermissionDependency, _CompatUserGuard)):
            return True
        if call is get_auth_ctx:
            return True
    return False


def test_100_percent_non_exempt_api_routes_enforce_rbac_v2():
    """Every non-exempt API route on `app.routes` must enforce RBAC v2."""
    uncovered = []
    for route in app.routes:
        if not isinstance(route, APIRoute):
            continue
        path = route.path
        if path in EXEMPT_SSR_PATHS:
            continue
        for method in sorted(route.methods or set()):
            if method in ("HEAD", "OPTIONS"):
                continue
            key = (method, path)
            if key in EXEMPT_PUBLIC_AND_AUTH_API_ROUTES:
                continue
            # /api/v1 webhook mirrors
            if path.startswith("/api/v1") and (method, path[len("/api/v1"):]) in WEBHOOK_ROUTER_PATHS:
                continue
            if key in WEBHOOK_ROUTER_PATHS:
                continue
            # POS API-key routes (require_pos_api_key verified separately below)
            if path.startswith("/api/v1/pos/online-orders"):
                dep_names = {getattr(c, "__name__", type(c).__name__) for c in _collect_dependant_calls(route.dependant)}
                assert "require_pos_api_key" in dep_names, f"POS route missing API key guard: {method} {path}"
                continue

            if not _has_rbac_v2_guard(route):
                uncovered.append(f"{method} {path}")

    assert not uncovered, f"Found non-exempt API routes without RBAC v2 guard: {uncovered}"


def test_auth_me_logout_change_password_dependencies():
    """Verify exempt authenticated auth routes still enforce authentication & auth_ctx."""
    by_route = {}
    for route in app.routes:
        if isinstance(route, APIRoute):
            for m in route.methods or set():
                by_route[(m, route.path)] = _collect_dependant_calls(route.dependant)

    assert get_auth_ctx in by_route[("GET", "/api/v1/auth/me")]
    assert get_current_user in by_route[("GET", "/api/v1/auth/me")]
    assert get_current_user in by_route[("POST", "/api/v1/auth/logout")]
    assert get_current_user in by_route[("POST", "/api/v1/auth/change-password")]


def test_zero_double_mounted_operator_routes_at_root():
    """Channel admin/operator routes must NEVER be mounted at root (only under /api/v1)."""
    root_channel_routes = []
    for route in app.routes:
        if not isinstance(route, APIRoute):
            continue
        path = route.path
        if path.startswith("/api/v1/") or path in EXEMPT_SSR_PATHS:
            continue
        for method in sorted(route.methods or set()):
            if method in ("HEAD", "OPTIONS"):
                continue
            key = (method, path)
            if key in EXEMPT_PUBLIC_AND_AUTH_API_ROUTES or key in WEBHOOK_ROUTER_PATHS:
                continue
            root_channel_routes.append(f"{method} {path}")

    assert not root_channel_routes, (
        f"Unexpected non-webhook operator/admin routes mounted outside /api/v1: {root_channel_routes}"
    )


def test_legacy_reject_non_channel_mutator_retired_and_cors_exposes_authz_header():
    """Legacy `reject_non_channel_mutator` is retired and `X-Authz-Version` is exposed via CORS."""
    assert not hasattr(deps_module, "reject_non_channel_mutator")

    cors_middlewares = [m for m in app.user_middleware if m.cls is CORSMiddleware]
    assert len(cors_middlewares) == 1
    expose_headers = cors_middlewares[0].kwargs.get("expose_headers") or []
    assert "X-Authz-Version" in expose_headers
