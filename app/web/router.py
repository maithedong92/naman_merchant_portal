import html
from pathlib import Path
from typing import Iterable, Optional
from urllib.parse import quote

from fastapi import APIRouter, Depends, HTTPException, Request
from fastapi.responses import HTMLResponse, RedirectResponse
from fastapi.templating import Jinja2Templates
from sqlalchemy import select
from sqlalchemy.exc import SQLAlchemyError
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.orm import selectinload

from app.core.config import get_settings
from app.core.database import get_optional_db
from app.core.exceptions import UnauthorizedError
from app.core.security import decode_token
from app.models.rbac import Role, UserStore
from app.models.user import User
from app.services.authz_service import EffectiveAuthContext, authz_service

BASE_DIR = Path(__file__).resolve().parent.parent
TEMPLATES_DIR = BASE_DIR / "templates"

templates = Jinja2Templates(directory=str(TEMPLATES_DIR))
settings = get_settings()

web_router = APIRouter(include_in_schema=False)

NO_STORE_HEADERS = {
    "Cache-Control": "no-cache, no-store, must-revalidate",
    "Pragma": "no-cache",
    "Expires": "0",
}


async def _get_authenticated_web_user(
    request: Request,
    db: Optional[AsyncSession],
) -> Optional[User]:
    """Validate the HttpOnly `naman_access_token` cookie on the server before rendering any UI."""
    token = request.cookies.get("naman_access_token")
    if not token or db is None:
        return None
    try:
        payload = decode_token(token)
        if not payload or payload.get("type") != "access":
            return None
        user_id = payload.get("sub")
        if not user_id:
            return None

        raw_ver = payload.get("ver", 0)
        token_ver = int(0 if raw_ver is None else raw_ver)

        result = await db.execute(
            select(User)
            .options(
                selectinload(User.store),
                selectinload(User.rbac_role).selectinload(Role.permissions),
                selectinload(User.rbac_role).selectinload(Role.route_permissions),
                selectinload(User.assigned_stores).selectinload(UserStore.store),
                selectinload(User.route_overrides),
            )
            .where(User.id == user_id)
        )
        user = result.scalar_one_or_none()
    except SQLAlchemyError as exc:
        raise HTTPException(
            status_code=503,
            detail="Hệ thống đang bảo trì kết nối cơ sở dữ liệu. Vui lòng thử lại sau.",
        ) from exc
    except (UnauthorizedError, ValueError, TypeError):
        return None

    if not user or not user.is_active or getattr(user, "portal_disabled", False):
        return None
    current_ver = int(getattr(user, "token_version", 0) or 0)
    if token_ver != current_ver:
        return None
    return user


def _login_redirect(request: Request) -> RedirectResponse:
    """Redirect unauthenticated browser requests directly to /admin/login without rendering UI."""
    target = request.url.path or "/admin"
    if request.url.query:
        target = f"{target}?{request.url.query}"
    login_url = f"/admin/login?redirect={quote(target, safe='/')}"
    return RedirectResponse(url=login_url, status_code=302, headers=NO_STORE_HEADERS)


def _render_forbidden_html(
    ctx: EffectiveAuthContext,
    required_caps: Iterable[str],
) -> HTMLResponse:
    safe_name = html.escape(ctx.full_name or ctx.username or "Người dùng")
    safe_role = html.escape(ctx.role_name_vi or ctx.role_code)
    safe_home = html.escape(ctx.default_route or "/admin/orders")
    safe_caps = html.escape(", ".join(required_caps))
    body = f"""<!DOCTYPE html>
<html lang="vi">
<head>
  <meta charset="UTF-8" />
  <meta name="viewport" content="width=device-width, initial-scale=1.0" />
  <title>403 — Không có quyền truy cập | {html.escape(settings.APP_NAME)}</title>
  <link rel="stylesheet" href="/static/css/tailwind.css" />
</head>
<body class="bg-slate-50 text-slate-900 min-h-screen flex items-center justify-center p-6">
  <main class="max-w-lg w-full bg-white rounded-3xl border border-slate-200/80 shadow-apple-card p-8 text-center">
    <div class="w-14 h-14 mx-auto rounded-2xl bg-rose-50 border border-rose-200 text-rose-600 flex items-center justify-center text-2xl font-bold mb-4">403</div>
    <h1 class="text-xl font-bold text-slate-900">Không có quyền truy cập trang này</h1>
    <p class="text-sm text-slate-600 mt-2">
      Tài khoản <strong>{safe_name}</strong> ({safe_role}) hiện chưa được cấp quyền truy cập chức năng này.
    </p>
    <p class="text-xs font-mono text-slate-400 mt-3">Yêu cầu quyền: {safe_caps}</p>
    <div class="mt-6 flex items-center justify-center gap-3">
      <a href="{safe_home}" class="px-5 py-2.5 rounded-xl bg-emerald-600 hover:bg-emerald-700 text-white text-sm font-semibold transition-colors">
        Quay về trang chính
      </a>
    </div>
  </main>
</body>
</html>"""
    return HTMLResponse(content=body, status_code=403, headers=NO_STORE_HEADERS)


async def _resolve_web_authz(
    request: Request,
    user: User,
    db: Optional[AsyncSession],
) -> EffectiveAuthContext:
    try:
        ctx = await authz_service.resolve_context(
            user,
            db if isinstance(db, AsyncSession) else None,
        )
    except SQLAlchemyError as exc:
        raise HTTPException(
            status_code=503,
            detail="Hệ thống đang bảo trì kết nối cơ sở dữ liệu. Vui lòng thử lại sau.",
        ) from exc
    request.state.auth_ctx = ctx
    request.state.authz_version = ctx.x_authz_version
    return ctx


_FALLBACK_LANDING_CANDIDATES = (
    ("/admin", "route.admin_dashboard", "channels.view"),
    ("/admin/orders", "route.orders", "orders.view"),
    ("/admin/inventory", "route.inventory", "inventory.view"),
    ("/admin/stock-check", "route.stock_check", "inventory.cross_channel_inspect"),
    ("/admin/reports", "route.reports", "reports.view_operational"),
    ("/admin/promotions", "route.promotions", "promotions.view"),
    ("/admin/users", "route.users", "users.view"),
    ("/system-status", "route.system_status", "system.view_health"),
    ("/admin/sync-monitor", "route.sync_monitor", "system.view_health"),
    ("/admin/backup-monitor", "route.backup_monitor", "system.admin"),
    ("/admin/haravan-decoy", "route.haravan_decoy", "system.admin"),
)

_ROUTE_KEY_BY_PATH = {path: rkey for path, rkey, _ in _FALLBACK_LANDING_CANDIDATES}


def _resolve_landing_route(
    ctx: EffectiveAuthContext,
    *,
    exclude_path: Optional[str] = None,
) -> Optional[str]:
    """Resolve a permitted landing route, preventing self-redirect loops when a role/user route is revoked."""
    if ctx.store_scope == "UNASSIGNED":
        return "/admin/onboarding-pending"
    preferred = ctx.default_route or "/admin/orders"
    if preferred != exclude_path:
        rkey = _ROUTE_KEY_BY_PATH.get(preferred)
        if rkey is None or ctx.can_access_route(rkey):
            return preferred
    for route, rkey, _ in _FALLBACK_LANDING_CANDIDATES:
        if route != exclude_path and ctx.can_access_route(rkey):
            return route
    return None


async def _render_protected_page(
    request: Request,
    db: Optional[AsyncSession],
    template_name: str,
    active_page: str,
    required_caps: Iterable[str] = (),
    *,
    route_key: Optional[str] = None,
    extra_context: Optional[dict] = None,
) -> HTMLResponse | RedirectResponse:
    """
    Centralized SSR Authorization Gate:
    1. Authenticate cookie -> 302 /admin/login?redirect=...
    2. Resolve EffectiveAuthContext -> attach X-Authz-Version
    3. UNASSIGNED store_scope -> 302 /admin/onboarding-pending
    4. Route & capability check:
       - /admin -> 302 ctx.default_route / permitted fallback
       - explicit protected route -> HTTP 403 HTML
    5. Inject current_user, auth_ctx, can, can_route into Jinja context.
    """
    user = await _get_authenticated_web_user(request, db)
    if not user:
        return _login_redirect(request)

    ctx = await _resolve_web_authz(request, user, db)

    if ctx.store_scope == "UNASSIGNED" and request.url.path != "/admin/onboarding-pending":
        return RedirectResponse(
            url="/admin/onboarding-pending",
            status_code=302,
            headers=NO_STORE_HEADERS,
        )

    caps_tuple = tuple(required_caps)
    if route_key:
        allowed_page = ctx.can_access_route(route_key)
    else:
        allowed_page = (not caps_tuple) or any(ctx.can(cap) for cap in caps_tuple)

    if not allowed_page:
        if request.url.path == "/admin":
            fallback = _resolve_landing_route(ctx, exclude_path="/admin")
            if fallback and fallback != request.url.path:
                return RedirectResponse(
                    url=fallback,
                    status_code=302,
                    headers=NO_STORE_HEADERS,
                )
        return _render_forbidden_html(ctx, (route_key,) if route_key else caps_tuple)

    template_ctx = {
        "request": request,
        "active_page": active_page,
        "current_user": user,
        "auth_ctx": ctx.to_public_dict(),
        "can": ctx.can,
        "can_route": ctx.can_access_route,
        "app_name": settings.APP_NAME,
        "app_version": settings.APP_VERSION,
        "environment": settings.ENVIRONMENT,
    }
    if extra_context:
        template_ctx.update(extra_context)
    return templates.TemplateResponse(
        request=request,
        name=template_name,
        context=template_ctx,
        headers=NO_STORE_HEADERS,
    )


@web_router.get("/", response_class=HTMLResponse)
async def home_redirect(
    request: Request,
    db: Optional[AsyncSession] = Depends(get_optional_db),
):
    """Redirect home route to user's landing route if authenticated, otherwise /admin/login."""
    user = await _get_authenticated_web_user(request, db)
    if not user:
        return RedirectResponse(url="/admin/login", status_code=302, headers=NO_STORE_HEADERS)
    ctx = await _resolve_web_authz(request, user, db)
    target = _resolve_landing_route(ctx)
    if not target:
        return _render_forbidden_html(ctx, ("channels.view", "orders.view"))
    return RedirectResponse(url=target, status_code=302, headers=NO_STORE_HEADERS)


@web_router.get("/admin/onboarding-pending", response_class=HTMLResponse)
async def onboarding_pending_page(
    request: Request,
    db: Optional[AsyncSession] = Depends(get_optional_db),
):
    """Serve Onboarding Pending holding screen for UNASSIGNED accounts."""
    user = await _get_authenticated_web_user(request, db)
    if not user:
        return _login_redirect(request)
    ctx = await _resolve_web_authz(request, user, db)
    if ctx.store_scope != "UNASSIGNED":
        target = _resolve_landing_route(ctx) or "/admin/orders"
        return RedirectResponse(url=target, status_code=302, headers=NO_STORE_HEADERS)
    return templates.TemplateResponse(
        request=request,
        name="onboarding_pending.html",
        context={
            "request": request,
            "active_page": "onboarding_pending",
            "current_user": user,
            "auth_ctx": ctx.to_public_dict(),
            "can": ctx.can,
            "app_name": settings.APP_NAME,
            "app_version": settings.APP_VERSION,
            "environment": settings.ENVIRONMENT,
        },
        headers=NO_STORE_HEADERS,
    )


@web_router.get("/admin", response_class=HTMLResponse)
async def admin_dashboard(
    request: Request,
    db: Optional[AsyncSession] = Depends(get_optional_db),
):
    """Serve Admin Dashboard Overview page (requires `channels.view`; otherwise redirects to default_route)."""
    return await _render_protected_page(
        request,
        db,
        "admin_dashboard.html",
        "dashboard",
        required_caps=("channels.view",),
        route_key="route.admin_dashboard",
        extra_context={"debug": settings.DEBUG},
    )


@web_router.get("/system-status", response_class=HTMLResponse)
@web_router.get("/admin/system-status", response_class=HTMLResponse)
async def system_status_page(
    request: Request,
    db: Optional[AsyncSession] = Depends(get_optional_db),
):
    """Serve System Status & Operational Error Incident Management page (`system.view_health`)."""
    return await _render_protected_page(
        request,
        db,
        "system_status.html",
        "system_status",
        required_caps=("system.view_health",),
        route_key="route.system_status",
    )


@web_router.get("/sync-monitor", response_class=HTMLResponse)
@web_router.get("/admin/sync-monitor", response_class=HTMLResponse)
async def sync_monitor_page(
    request: Request,
    db: Optional[AsyncSession] = Depends(get_optional_db),
):
    """Serve Cross-Channel Sync Observability & Price Drift Monitor page (`system.view_health`)."""
    return await _render_protected_page(
        request,
        db,
        "sync_monitor.html",
        "sync_monitor",
        required_caps=("system.view_health",),
        route_key="route.sync_monitor",
    )


@web_router.get("/backup-monitor", response_class=HTMLResponse)
@web_router.get("/admin/backup-monitor", response_class=HTMLResponse)
async def backup_monitor_page(
    request: Request,
    db: Optional[AsyncSession] = Depends(get_optional_db),
):
    """Serve 2-Tier Backup & Disaster Recovery Monitor page (`system.admin`)."""
    return await _render_protected_page(
        request,
        db,
        "backup_monitor.html",
        "backup_monitor",
        required_caps=("system.admin",),
        route_key="route.backup_monitor",
    )


@web_router.get("/backup-monitor/gdrive-guide", response_class=HTMLResponse)
@web_router.get("/admin/backup-monitor/gdrive-guide", response_class=HTMLResponse)
async def backup_gdrive_guide_page(
    request: Request,
    db: Optional[AsyncSession] = Depends(get_optional_db),
):
    """Serve Google Drive OAuth Token Setup Guide page (`system.admin`)."""
    return await _render_protected_page(
        request,
        db,
        "backup_gdrive_guide.html",
        "backup_monitor",
        required_caps=("system.admin",),
        route_key="route.backup_monitor",
    )


@web_router.get("/orders", response_class=HTMLResponse)
@web_router.get("/admin/orders", response_class=HTMLResponse)
async def orders_dispatch_page(
    request: Request,
    db: Optional[AsyncSession] = Depends(get_optional_db),
):
    """Serve Unified Orders Dispatching & Management page (`orders.view`)."""
    return await _render_protected_page(
        request,
        db,
        "orders.html",
        "orders",
        required_caps=("orders.view",),
        route_key="route.orders",
    )


@web_router.get("/reports", response_class=HTMLResponse)
@web_router.get("/admin/reports", response_class=HTMLResponse)
async def reports_analytics_page(
    request: Request,
    db: Optional[AsyncSession] = Depends(get_optional_db),
):
    """Serve Multi-Channel Analytics, Reporting & Reconciliation page (`reports.view_operational`)."""
    return await _render_protected_page(
        request,
        db,
        "reports.html",
        "reports",
        required_caps=("reports.view_operational",),
        route_key="route.reports",
    )


@web_router.get("/inventory", response_class=HTMLResponse)
@web_router.get("/admin/inventory", response_class=HTMLResponse)
async def inventory_page(
    request: Request,
    db: Optional[AsyncSession] = Depends(get_optional_db),
):
    """Serve Omni-Channel Real-time Inventory & Menu Management page (`inventory.view`)."""
    return await _render_protected_page(
        request,
        db,
        "inventory.html",
        "inventory",
        required_caps=("inventory.view",),
        route_key="route.inventory",
    )


@web_router.get("/stock-check", response_class=HTMLResponse)
@web_router.get("/admin/stock-check", response_class=HTMLResponse)
async def cross_channel_stock_check_page(
    request: Request,
    db: Optional[AsyncSession] = Depends(get_optional_db),
):
    """Serve Cross-Channel Single-SKU Live Stock Inspector & Resync page (`inventory.cross_channel_inspect`)."""
    return await _render_protected_page(
        request,
        db,
        "stock_check.html",
        "inventory",
        required_caps=("inventory.cross_channel_inspect",),
        route_key="route.stock_check",
    )


@web_router.get("/promotions", response_class=HTMLResponse)
@web_router.get("/admin/promotions", response_class=HTMLResponse)
async def promotions_page(
    request: Request,
    db: Optional[AsyncSession] = Depends(get_optional_db),
):
    """Serve Poppies -> GrabMart & ShopeeMart Promotion Synchronization page (`promotions.view`)."""
    return await _render_protected_page(
        request,
        db,
        "promotions.html",
        "promotions",
        required_caps=("promotions.view",),
        route_key="route.promotions",
    )


@web_router.get("/users", response_class=HTMLResponse)
@web_router.get("/admin/users", response_class=HTMLResponse)
async def users_management_page(
    request: Request,
    db: Optional[AsyncSession] = Depends(get_optional_db),
):
    """Serve User Management & Store RBAC Administration page (`users.view`)."""
    return await _render_protected_page(
        request,
        db,
        "users.html",
        "users",
        required_caps=("users.view",),
        route_key="route.users",
    )


@web_router.get("/haravan-decoy", response_class=HTMLResponse)
@web_router.get("/admin/haravan-decoy", response_class=HTMLResponse)
async def haravan_decoy_page(
    request: Request,
    db: Optional[AsyncSession] = Depends(get_optional_db),
):
    """Serve Haravan Anti-Leak Decoy Control & Reporting Dashboard (`system.admin` only)."""
    return await _render_protected_page(
        request,
        db,
        "haravan_decoy.html",
        "haravan_decoy",
        required_caps=("system.admin",),
        route_key="route.haravan_decoy",
    )


@web_router.get("/admin/login", response_class=HTMLResponse)
async def admin_login_page(
    request: Request,
    db: Optional[AsyncSession] = Depends(get_optional_db),
):
    """Serve Admin Login page (redirects to landing route if already authenticated)."""
    user = await _get_authenticated_web_user(request, db)
    if user:
        ctx = await _resolve_web_authz(request, user, db)
        target = _resolve_landing_route(ctx) or "/admin/orders"
        return RedirectResponse(url=target, status_code=302, headers=NO_STORE_HEADERS)
    resp = templates.TemplateResponse(
        request=request,
        name="login.html",
        context={
            "request": request,
            "app_name": settings.APP_NAME,
            "app_version": settings.APP_VERSION,
        },
        headers=NO_STORE_HEADERS,
    )
    if request.cookies.get("naman_access_token"):
        resp.delete_cookie("naman_access_token", path="/")
    return resp


# ==============================================================================
# Design Review & Mockup Preview Routes (DEBUG only)
# ==============================================================================
def _ensure_debug_mode() -> None:
    if not settings.DEBUG:
        raise HTTPException(status_code=404, detail="Not Found")


@web_router.get("/preview", response_class=HTMLResponse)
async def preview_index_page(request: Request):
    """Serve Design Options Comparison & Interactive Review Hub (DEBUG only)."""
    _ensure_debug_mode()
    return templates.TemplateResponse(
        request=request,
        name="mockups/index.html",
        context={"request": request},
    )


@web_router.get("/preview/option1", response_class=HTMLResponse)
async def preview_option1_page(request: Request):
    """Serve Option 1: Modern SaaS (Linear & Vercel Ops) Mockup (DEBUG only)."""
    _ensure_debug_mode()
    return templates.TemplateResponse(
        request=request,
        name="mockups/option1_modern_saas.html",
        context={"request": request},
    )


@web_router.get("/preview/option2", response_class=HTMLResponse)
async def preview_option2_page(request: Request):
    """Serve Option 2: Industrial Logistics & Warehouse Ops Mockup (DEBUG only)."""
    _ensure_debug_mode()
    return templates.TemplateResponse(
        request=request,
        name="mockups/option2_industrial_ops.html",
        context={"request": request},
    )


@web_router.get("/preview/option3", response_class=HTMLResponse)
async def preview_option3_page(request: Request):
    """Serve Option 3: Apple Retail & Merchant Pro Mockup (DEBUG only)."""
    _ensure_debug_mode()
    return templates.TemplateResponse(
        request=request,
        name="mockups/option3_apple_retail.html",
        context={"request": request},
    )
