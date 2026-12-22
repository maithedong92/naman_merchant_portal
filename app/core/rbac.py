from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime, timezone
from enum import Enum
from typing import Dict, FrozenSet, Iterable, Optional, Set, Tuple
import uuid

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession


class ScopeMode(str, Enum):
    STORE_SCOPED = "STORE_SCOPED"
    GLOBAL_ONLY = "GLOBAL_ONLY"


class StoreScope(str, Enum):
    ALL_STORES = "ALL_STORES"
    SELECTED_STORES = "SELECTED_STORES"
    UNASSIGNED = "UNASSIGNED"


class AuthSource(str, Enum):
    POPPIES_SYNCED = "POPPIES_SYNCED"
    LOCAL = "LOCAL"


@dataclass(frozen=True)
class CapabilityDef:
    key: str
    label_vi: str
    domain: str
    domain_label_vi: str
    scope_mode: ScopeMode
    implies: Tuple[str, ...] = ()
    is_it_locked: bool = False
    is_sensitive: bool = False


@dataclass(frozen=True)
class RolePresetDef:
    code: str
    name_vi: str
    description_vi: str
    role_rank: int
    allowed_scopes: Tuple[str, ...]
    is_system: bool
    is_immutable: bool
    is_active: bool
    default_route: str
    permissions: FrozenSet[str]
    legacy_role: str


# ==============================================================================
# 22 Canonical Business Capabilities (SPEC.md §6.1 / Blueprint §2.3)
# ==============================================================================

CAPABILITIES: Tuple[CapabilityDef, ...] = (
    # 1. Đơn hàng & Điều phối
    CapabilityDef(
        key="orders.view",
        label_vi="Xem đơn đa kênh, đánh giá & vận đơn theo chi nhánh",
        domain="orders",
        domain_label_vi="Đơn hàng & Điều phối",
        scope_mode=ScopeMode.STORE_SCOPED,
        implies=(),
        is_it_locked=False,
        is_sensitive=False,
    ),
    CapabilityDef(
        key="orders.process",
        label_vi="Xác nhận, đóng gói, giao đơn, ghi chú/tệp đính kèm & trả đơn hết hàng",
        domain="orders",
        domain_label_vi="Đơn hàng & Điều phối",
        scope_mode=ScopeMode.STORE_SCOPED,
        implies=("orders.view",),
        is_it_locked=False,
        is_sensitive=False,
    ),
    CapabilityDef(
        key="orders.cancel",
        label_vi="Hủy đơn & xác nhận/khiếu nại hoàn trả",
        domain="orders",
        domain_label_vi="Đơn hàng & Điều phối",
        scope_mode=ScopeMode.STORE_SCOPED,
        implies=("orders.view",),
        is_it_locked=False,
        is_sensitive=False,
    ),
    CapabilityDef(
        key="orders.dispatch",
        label_vi="Điều phối/chỉ định chi nhánh & ghi chú/tệp Haravan của CS",
        domain="orders",
        domain_label_vi="Đơn hàng & Điều phối",
        scope_mode=ScopeMode.GLOBAL_ONLY,
        implies=("orders.view",),
        is_it_locked=False,
        is_sensitive=False,
    ),
    CapabilityDef(
        key="orders.quick_create",
        label_vi="Tạo đơn nhanh (Quick Order & tra cứu khách hàng)",
        domain="orders",
        domain_label_vi="Đơn hàng & Điều phối",
        scope_mode=ScopeMode.STORE_SCOPED,
        implies=("orders.view",),
        is_it_locked=False,
        is_sensitive=False,
    ),
    CapabilityDef(
        key="orders.price_override",
        label_vi="Sửa giá bán trực tiếp trên đơn nhanh",
        domain="orders",
        domain_label_vi="Đơn hàng & Điều phối",
        scope_mode=ScopeMode.STORE_SCOPED,
        implies=("orders.view",),
        is_it_locked=False,
        is_sensitive=False,
    ),
    # 2. Kho & Tồn ERP
    CapabilityDef(
        key="inventory.view",
        label_vi="Xem tồn kho đa kênh & đối chiếu SKU",
        domain="inventory",
        domain_label_vi="Kho & Tồn ERP",
        scope_mode=ScopeMode.STORE_SCOPED,
        implies=(),
        is_it_locked=False,
        is_sensitive=False,
    ),
    CapabilityDef(
        key="inventory.update_stock",
        label_vi="Cập nhật tồn & đồng bộ tồn lên kênh bán (không gồm đẩy giá)",
        domain="inventory",
        domain_label_vi="Kho & Tồn ERP",
        scope_mode=ScopeMode.STORE_SCOPED,
        implies=("inventory.view",),
        is_it_locked=False,
        is_sensitive=False,
    ),
    CapabilityDef(
        key="inventory.cross_channel_inspect",
        label_vi="Đối soát tồn kho đa sàn theo từng SKU",
        domain="inventory",
        domain_label_vi="Kho & Tồn ERP",
        scope_mode=ScopeMode.STORE_SCOPED,
        implies=("inventory.view",),
        is_it_locked=False,
        is_sensitive=False,
    ),
    CapabilityDef(
        key="inventory.poppies_sync",
        label_vi="Kích hoạt đồng bộ tồn kho từ ERP Poppies",
        domain="inventory",
        domain_label_vi="Kho & Tồn ERP",
        scope_mode=ScopeMode.GLOBAL_ONLY,
        implies=("inventory.update_stock", "inventory.view"),
        is_it_locked=False,
        is_sensitive=False,
    ),
    # 3. Sản phẩm & Khuyến mãi
    CapabilityDef(
        key="catalog.view",
        label_vi="Xem danh mục sản phẩm & bảng giá",
        domain="catalog",
        domain_label_vi="Sản phẩm & Khuyến mãi",
        scope_mode=ScopeMode.STORE_SCOPED,
        implies=(),
        is_it_locked=False,
        is_sensitive=False,
    ),
    CapabilityDef(
        key="catalog.manage",
        label_vi="Quản lý sản phẩm, đẩy SKU/outlet ShopeeMart, bảng giá, sync menu & sync_price",
        domain="catalog",
        domain_label_vi="Sản phẩm & Khuyến mãi",
        scope_mode=ScopeMode.GLOBAL_ONLY,
        implies=("catalog.view",),
        is_it_locked=False,
        is_sensitive=True,
    ),
    CapabilityDef(
        key="promotions.view",
        label_vi="Xem chương trình khuyến mãi",
        domain="promotions",
        domain_label_vi="Sản phẩm & Khuyến mãi",
        scope_mode=ScopeMode.STORE_SCOPED,
        implies=(),
        is_it_locked=False,
        is_sensitive=False,
    ),
    CapabilityDef(
        key="promotions.manage",
        label_vi="Đồng bộ, tạm dừng & cấu hình khuyến mãi Poppies toàn chuỗi",
        domain="promotions",
        domain_label_vi="Sản phẩm & Khuyến mãi",
        scope_mode=ScopeMode.GLOBAL_ONLY,
        implies=("promotions.view",),
        is_it_locked=False,
        is_sensitive=True,
    ),
    # 4. Báo cáo & Đối soát
    CapabilityDef(
        key="reports.view_operational",
        label_vi="Xem báo cáo vận hành (số đơn, tỷ lệ hoàn tất/hủy — không gồm doanh thu)",
        domain="reports",
        domain_label_vi="Báo cáo & Đối soát",
        scope_mode=ScopeMode.STORE_SCOPED,
        implies=(),
        is_it_locked=False,
        is_sensitive=False,
    ),
    CapabilityDef(
        key="reports.view_financial",
        label_vi="Xem doanh thu, đối soát tài chính & ShopeeMart escrow",
        domain="reports",
        domain_label_vi="Báo cáo & Đối soát",
        scope_mode=ScopeMode.STORE_SCOPED,
        implies=("reports.view_operational",),
        is_it_locked=False,
        is_sensitive=True,
    ),
    CapabilityDef(
        key="reports.export",
        label_vi="Xuất file Excel/CSV báo cáo & đơn hàng",
        domain="reports",
        domain_label_vi="Báo cáo & Đối soát",
        scope_mode=ScopeMode.STORE_SCOPED,
        implies=("reports.view_operational",),
        is_it_locked=False,
        is_sensitive=False,
    ),
    # 5. Kênh bán & Hệ thống
    CapabilityDef(
        key="channels.view",
        label_vi="Xem bảng điều khiển kết nối kênh bán & trạng thái đồng bộ kênh",
        domain="channels",
        domain_label_vi="Kênh bán & Hệ thống",
        scope_mode=ScopeMode.STORE_SCOPED,
        implies=(),
        is_it_locked=False,
        is_sensitive=False,
    ),
    CapabilityDef(
        key="system.view_health",
        label_vi="Xem sức khỏe hệ thống, danh sách lỗi (đã ẩn stack trace) & daily audit",
        domain="system",
        domain_label_vi="Kênh bán & Hệ thống",
        scope_mode=ScopeMode.GLOBAL_ONLY,
        implies=(),
        is_it_locked=False,
        is_sensitive=False,
    ),
    # 6. Nhân sự & Quản trị IT
    CapabilityDef(
        key="users.view",
        label_vi="Xem danh sách nhân sự, trạng thái đồng bộ Poppies, cấu hình vai trò & nhật ký",
        domain="users",
        domain_label_vi="Nhân sự & Quản trị IT",
        scope_mode=ScopeMode.GLOBAL_ONLY,
        implies=(),
        is_it_locked=False,
        is_sensitive=False,
    ),
    CapabilityDef(
        key="users.manage",
        label_vi="Gán vai trò cấp dưới, gán chi nhánh, mở khóa, chặn Portal & Poppies delta sync",
        domain="users",
        domain_label_vi="Nhân sự & Quản trị IT",
        scope_mode=ScopeMode.GLOBAL_ONLY,
        implies=("users.view",),
        is_it_locked=True,
        is_sensitive=True,
    ),
    CapabilityDef(
        key="system.admin",
        label_vi="Quản trị IT tối cao: cấu hình OAuth/API, sửa Role, tạo user local & xử lý sự cố",
        domain="system",
        domain_label_vi="Nhân sự & Quản trị IT",
        scope_mode=ScopeMode.GLOBAL_ONLY,
        implies=("system.view_health", "users.manage", "users.view"),
        is_it_locked=True,
        is_sensitive=True,
    ),
)

CAPABILITY_MAP: Dict[str, CapabilityDef] = {c.key: c for c in CAPABILITIES}
ALL_CAPABILITY_KEYS: FrozenSet[str] = frozenset(CAPABILITY_MAP.keys())
IT_LOCKED_CAPABILITIES: FrozenSet[str] = frozenset(
    c.key for c in CAPABILITIES if c.is_it_locked
)
SENSITIVE_CAPABILITIES: FrozenSet[str] = frozenset(
    c.key for c in CAPABILITIES if c.is_sensitive
)


def expand_implied_permissions(permissions: Iterable[str]) -> FrozenSet[str]:
    """Compute transitive closure over capability `implies` DAG."""
    closure: Set[str] = {p for p in permissions if p in CAPABILITY_MAP}
    stack = list(closure)
    while stack:
        key = stack.pop()
        cap = CAPABILITY_MAP.get(key)
        if not cap:
            continue
        for implied in cap.implies:
            if implied in CAPABILITY_MAP and implied not in closure:
                closure.add(implied)
                stack.append(implied)
    return frozenset(closure)


# ==============================================================================
# 8 Seeded Role Presets (SPEC.md §6.1 / Blueprint §2.2 & §2.3)
# ==============================================================================

_STORE_MANAGER_PERMS: FrozenSet[str] = frozenset(
    {
        "orders.view",
        "orders.process",
        "orders.cancel",
        "orders.quick_create",
        "orders.price_override",
        "inventory.view",
        "inventory.update_stock",
        "inventory.cross_channel_inspect",
        "catalog.view",
        "promotions.view",
        "reports.view_operational",
        "reports.view_financial",
        "reports.export",
        "channels.view",
    }
)

ROLE_PRESETS: Tuple[RolePresetDef, ...] = (
    RolePresetDef(
        code="SUPER_ADMIN",
        name_vi="Quản trị hệ thống (IT)",
        description_vi="Toàn quyền quản trị hệ thống, cấu hình kênh, phân quyền và nhân sự toàn chuỗi.",
        role_rank=100,
        allowed_scopes=("ALL_STORES",),
        is_system=True,
        is_immutable=True,
        is_active=True,
        default_route="/admin",
        permissions=ALL_CAPABILITY_KEYS,
        legacy_role="SUPER_ADMIN",
    ),
    RolePresetDef(
        code="HEAD_OFFICE_MANAGER",
        name_vi="Quản lý Tổng bộ (HQ)",
        description_vi="Quản lý vận hành, doanh thu, danh mục, khuyến mãi và nhân sự cấp dưới toàn chuỗi.",
        role_rank=80,
        allowed_scopes=("ALL_STORES",),
        is_system=True,
        is_immutable=False,
        is_active=True,
        default_route="/admin",
        permissions=frozenset(ALL_CAPABILITY_KEYS - {"system.admin"}),
        legacy_role="STORE_MANAGER",
    ),
    RolePresetDef(
        code="CLUSTER_MANAGER",
        name_vi="Quản lý Cụm chi nhánh",
        description_vi="Quản lý vận hành & tài chính cho nhiều chi nhánh được gán (mở ở Phase 3B).",
        role_rank=70,
        allowed_scopes=("SELECTED_STORES", "UNASSIGNED"),
        is_system=True,
        is_immutable=False,
        is_active=False,
        default_route="/admin",
        permissions=_STORE_MANAGER_PERMS,
        legacy_role="STORE_MANAGER",
    ),
    RolePresetDef(
        code="STORE_MANAGER",
        name_vi="Cửa hàng trưởng",
        description_vi="Quản lý đơn hàng, tồn kho và báo cáo doanh thu tại chi nhánh được phân công.",
        role_rank=60,
        allowed_scopes=("SELECTED_STORES", "UNASSIGNED"),
        is_system=True,
        is_immutable=False,
        is_active=True,
        default_route="/admin",
        permissions=_STORE_MANAGER_PERMS,
        legacy_role="STORE_MANAGER",
    ),
    RolePresetDef(
        code="CS_DISPATCHER",
        name_vi="Điều phối CSKH",
        description_vi="Xem và điều phối đơn hàng toàn chuỗi, tạo đơn nhanh và theo dõi vận hành.",
        role_rank=50,
        allowed_scopes=("ALL_STORES",),
        is_system=True,
        is_immutable=False,
        is_active=True,
        default_route="/admin/orders",
        permissions=frozenset(
            {
                "orders.view",
                "orders.cancel",
                "orders.dispatch",
                "orders.quick_create",
                "orders.price_override",
                "inventory.view",
                "inventory.cross_channel_inspect",
                "catalog.view",
                "promotions.view",
                "reports.view_operational",
                "channels.view",
            }
        ),
        legacy_role="CS",
    ),
    RolePresetDef(
        code="MARKETING_OPS",
        name_vi="Vận hành Marketing",
        description_vi="Quản lý danh mục sản phẩm, bảng giá và chương trình khuyến mãi toàn chuỗi (mở ở Phase 3B).",
        role_rank=50,
        allowed_scopes=("ALL_STORES",),
        is_system=True,
        is_immutable=False,
        is_active=False,
        default_route="/admin/promotions",
        permissions=frozenset(
            {
                "orders.view",
                "inventory.view",
                "inventory.cross_channel_inspect",
                "catalog.view",
                "catalog.manage",
                "promotions.view",
                "promotions.manage",
                "reports.view_operational",
            }
        ),
        legacy_role="READ_ONLY",
    ),
    RolePresetDef(
        code="FINANCE_AUDITOR",
        name_vi="Kiểm toán Tài chính",
        description_vi="Xem báo cáo vận hành, doanh thu, đối soát tài chính và xuất báo cáo toàn chuỗi (chỉ đọc).",
        role_rank=40,
        allowed_scopes=("ALL_STORES",),
        is_system=True,
        is_immutable=False,
        is_active=True,
        default_route="/admin/reports",
        permissions=frozenset(
            {
                "orders.view",
                "inventory.view",
                "catalog.view",
                "promotions.view",
                "reports.view_operational",
                "reports.view_financial",
                "reports.export",
            }
        ),
        legacy_role="HQ_AUDITOR",
    ),
    RolePresetDef(
        code="STORE_STAFF",
        name_vi="Nhân viên chi nhánh",
        description_vi="Xử lý đơn hàng, tạo đơn nhanh và cập nhật tồn kho tại chi nhánh được phân công.",
        role_rank=20,
        allowed_scopes=("SELECTED_STORES", "UNASSIGNED"),
        is_system=True,
        is_immutable=False,
        is_active=True,
        default_route="/admin/orders",
        permissions=frozenset(
            {
                "orders.view",
                "orders.process",
                "orders.cancel",
                "orders.quick_create",
                "inventory.view",
                "inventory.update_stock",
                "inventory.cross_channel_inspect",
                "catalog.view",
                "promotions.view",
            }
        ),
        legacy_role="STAFF",
    ),
)

ROLE_PRESET_MAP: Dict[str, RolePresetDef] = {r.code: r for r in ROLE_PRESETS}
ROLE_DEFAULT_ROUTES: Dict[str, str] = {r.code: r.default_route for r in ROLE_PRESETS}


# ==============================================================================
# Canonical Protected Web Routes Registry (Role Route Matrix + User Overrides)
# ==============================================================================


@dataclass(frozen=True)
class RoutePermissionDef:
    key: str
    path: str
    label_vi: str
    description_vi: str
    group: str
    group_label_vi: str
    default_cap: str
    is_it_locked: bool = False


WEB_ROUTES: Tuple[RoutePermissionDef, ...] = (
    RoutePermissionDef(
        key="route.admin_dashboard",
        path="/admin",
        label_vi="Tổng quan & Kết nối Kênh bán",
        description_vi="Bảng điều khiển tích hợp đa kênh (ShopeeFood, GrabMart, ShopeeMart, Shopee Mall).",
        group="operations",
        group_label_vi="Vận hành & Kênh bán",
        default_cap="channels.view",
        is_it_locked=False,
    ),
    RoutePermissionDef(
        key="route.orders",
        path="/admin/orders",
        label_vi="Điều phối Đơn hàng Đa kênh",
        description_vi="Xử lý đơn hàng đa sàn, Haravan, tạo đơn nhanh và quản lý vận đơn.",
        group="operations",
        group_label_vi="Vận hành & Kênh bán",
        default_cap="orders.view",
        is_it_locked=False,
    ),
    RoutePermissionDef(
        key="route.inventory",
        path="/admin/inventory",
        label_vi="Kho & Tồn kho ERP",
        description_vi="Tra cứu và cập nhật tồn kho đa kênh theo chi nhánh.",
        group="catalog",
        group_label_vi="Kho & Danh mục",
        default_cap="inventory.view",
        is_it_locked=False,
    ),
    RoutePermissionDef(
        key="route.stock_check",
        path="/admin/stock-check",
        label_vi="Kiểm Tồn Đa Sàn theo SKU",
        description_vi="Đối chiếu tồn kho trực tiếp từng SKU trên Arito, Haravan và các sàn.",
        group="catalog",
        group_label_vi="Kho & Danh mục",
        default_cap="inventory.cross_channel_inspect",
        is_it_locked=False,
    ),
    RoutePermissionDef(
        key="route.promotions",
        path="/admin/promotions",
        label_vi="Chương trình Khuyến mãi",
        description_vi="Theo dõi và đồng bộ chương trình khuyến mãi từ Poppies lên sàn.",
        group="catalog",
        group_label_vi="Kho & Danh mục",
        default_cap="promotions.view",
        is_it_locked=False,
    ),
    RoutePermissionDef(
        key="route.reports",
        path="/admin/reports",
        label_vi="Báo cáo & Đối soát",
        description_vi="Báo cáo vận hành đơn hàng, doanh thu và xuất file Excel/CSV.",
        group="governance",
        group_label_vi="Báo cáo & Nhân sự",
        default_cap="reports.view_operational",
        is_it_locked=False,
    ),
    RoutePermissionDef(
        key="route.users",
        path="/admin/users",
        label_vi="Nhân sự & Phân quyền",
        description_vi="Quản trị tài khoản, phạm vi chi nhánh, ma trận vai trò và phân quyền trang.",
        group="governance",
        group_label_vi="Báo cáo & Nhân sự",
        default_cap="users.view",
        is_it_locked=False,
    ),
    RoutePermissionDef(
        key="route.system_status",
        path="/system-status",
        label_vi="Sức khỏe Hệ thống & Sự cố",
        description_vi="Giám sát kết nối dịch vụ, lỗi vận hành và báo cáo rà soát hằng ngày.",
        group="system",
        group_label_vi="Hệ thống & IT",
        default_cap="system.view_health",
        is_it_locked=False,
    ),
    RoutePermissionDef(
        key="route.sync_monitor",
        path="/admin/sync-monitor",
        label_vi="Giám sát Đồng bộ Đa kênh",
        description_vi="Theo dõi chi tiết đồng bộ giá, tồn, tên, menu, CTKM trên mọi sàn và truy vết nguồn lỗi.",
        group="system",
        group_label_vi="Hệ thống & IT",
        default_cap="system.view_health",
        is_it_locked=False,
    ),
    RoutePermissionDef(
        key="route.backup_monitor",
        path="/admin/backup-monitor",
        label_vi="Backup & Phục hồi DB",
        description_vi="Quản trị sao lưu PostgreSQL 2 tầng (Local & Google Drive Offsite).",
        group="system",
        group_label_vi="Hệ thống & IT",
        default_cap="system.admin",
        is_it_locked=True,
    ),
    RoutePermissionDef(
        key="route.haravan_decoy",
        path="/admin/haravan-decoy",
        label_vi="Đơn Nhiễu Chống Rò Rỉ Haravan",
        description_vi="Giám sát và cấu hình luồng tạo/hủy đơn nhiễu bảo vệ dữ liệu Haravan.",
        group="system",
        group_label_vi="Hệ thống & IT",
        default_cap="system.admin",
        is_it_locked=True,
    ),
)

WEB_ROUTE_MAP: Dict[str, RoutePermissionDef] = {r.key: r for r in WEB_ROUTES}
WEB_ROUTE_BY_PATH: Dict[str, RoutePermissionDef] = {r.path: r for r in WEB_ROUTES}
ALL_ROUTE_KEYS: FrozenSet[str] = frozenset(WEB_ROUTE_MAP.keys())
IT_LOCKED_ROUTES: FrozenSet[str] = frozenset(r.key for r in WEB_ROUTES if r.is_it_locked)
VALID_ROUTE_OVERRIDE_EFFECTS: FrozenSet[str] = frozenset({"ALLOW", "DENY"})


def compute_effective_routes(
    *,
    role_code: str,
    effective_active: bool,
    store_scope: str,
    base_permissions: FrozenSet[str],
    role_route_map: Optional[Dict[str, bool]] = None,
    user_override_map: Optional[Dict[str, str]] = None,
) -> Tuple[FrozenSet[str], Set[str]]:
    """
    Compute effective allowed route keys and any non-IT-locked view capabilities
    implicitly required by explicit ALLOW route grants.

    Precedence:
    1. Inactive or UNASSIGNED -> empty (only onboarding-pending)
    2. SUPER_ADMIN -> all routes (immutable anti-lockout)
    3. Per-user override (DENY > ALLOW)
    4. Role explicit route override (role_route_permissions)
    5. Default fallback via route.default_cap in base_permissions
    """
    if not effective_active or str(store_scope or "").upper() == "UNASSIGNED":
        return frozenset(), set()

    if role_code == "SUPER_ADMIN":
        return ALL_ROUTE_KEYS, set()

    r_map = role_route_map or {}
    u_map = user_override_map or {}
    has_sys_admin = "system.admin" in base_permissions
    allowed: Set[str] = set()
    granted_view_caps: Set[str] = set()

    for route in WEB_ROUTES:
        u_eff = str(u_map.get(route.key) or "").upper()
        explicit_allow = False
        if u_eff == "DENY":
            is_allowed = False
        elif u_eff == "ALLOW":
            if route.is_it_locked and not has_sys_admin:
                is_allowed = False
            else:
                is_allowed = True
                explicit_allow = True
        elif route.key in r_map:
            r_allow = bool(r_map[route.key])
            if r_allow and route.is_it_locked and not has_sys_admin:
                is_allowed = False
            else:
                is_allowed = r_allow
                explicit_allow = r_allow
        else:
            is_allowed = route.default_cap in base_permissions

        if is_allowed:
            allowed.add(route.key)
            if (
                explicit_allow
                and not route.is_it_locked
                and route.default_cap not in IT_LOCKED_CAPABILITIES
            ):
                granted_view_caps.add(route.default_cap)

    return frozenset(allowed), granted_view_caps


def deterministic_role_id(role_code: str) -> str:
    """Return a stable 36-char UUIDv5 for a canonical seeded role code."""
    return str(uuid.uuid5(uuid.NAMESPACE_DNS, f"naman.rbac.role.{role_code}"))


def map_legacy_role_to_v2_code(
    legacy_role: str,
    *,
    store_id: Optional[str] = None,
    is_superuser: bool = False,
) -> Optional[str]:
    """Map legacy `UserRole` + `store_id` to canonical v2 role code (returns None for READ_ONLY)."""
    if is_superuser or legacy_role == "SUPER_ADMIN":
        return "SUPER_ADMIN"
    if legacy_role == "STORE_MANAGER":
        return "STORE_MANAGER" if store_id else "HEAD_OFFICE_MANAGER"
    if legacy_role == "CS":
        return "CS_DISPATCHER"
    if legacy_role == "HQ_AUDITOR":
        return "FINANCE_AUDITOR"
    if legacy_role == "STAFF":
        return "STORE_STAFF"
    if legacy_role == "READ_ONLY":
        return None
    if legacy_role in ROLE_PRESET_MAP:
        return legacy_role
    return "STORE_STAFF"


async def ensure_rbac_seeded(db: AsyncSession) -> Dict[str, str]:
    """
    Idempotently seed all 8 canonical roles and their initial `role_permissions`.
    Preserves existing `Role` and `RolePermission` rows if already seeded so
    runtime permission toggles are never overwritten.
    Returns `{role_code: role_id}`.
    """
    from app.models.rbac import Role, RolePermission

    existing_roles = (await db.execute(select(Role))).scalars().all()
    role_ids_by_code: Dict[str, str] = {r.code: r.id for r in existing_roles}
    now_utc = datetime.now(timezone.utc)
    inserted_any = False

    for preset in ROLE_PRESETS:
        if preset.code in role_ids_by_code:
            continue
        rid = deterministic_role_id(preset.code)
        role_row = Role(
            id=rid,
            code=preset.code,
            name_vi=preset.name_vi,
            description_vi=preset.description_vi,
            role_rank=preset.role_rank,
            allowed_scopes=list(preset.allowed_scopes),
            is_system=preset.is_system,
            is_immutable=preset.is_immutable,
            is_active=preset.is_active,
            default_route=preset.default_route,
            created_at=now_utc,
            updated_at=now_utc,
        )
        db.add(role_row)
        for perm_key in sorted(preset.permissions):
            db.add(
                RolePermission(
                    role_id=rid,
                    permission_key=perm_key,
                    created_at=now_utc,
                )
            )
        role_ids_by_code[preset.code] = rid
        inserted_any = True

    if inserted_any:
        await db.flush()

    return role_ids_by_code
