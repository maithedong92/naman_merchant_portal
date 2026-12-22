from datetime import datetime
from typing import Any, Dict, List, Optional
from pydantic import BaseModel, ConfigDict, EmailStr, Field, field_validator, model_validator
from sqlalchemy import inspect as sa_inspect

from app.core.rbac import ROLE_PRESET_MAP, map_legacy_role_to_v2_code
from app.models.user import UserRole


def validate_password_policy(password: str) -> str:
    """Enforce bcrypt 72-byte UTF-8 limit and basic complexity (letter + digit)."""
    if len(password.encode("utf-8")) > 72:
        raise ValueError("Mật khẩu không được vượt quá 72 byte UTF-8.")
    if not any(c.isalpha() for c in password) or not any(c.isdigit() for c in password):
        raise ValueError("Mật khẩu phải chứa ít nhất 1 chữ cái và 1 chữ số.")
    return password


def _normalize_role_input(v: Any) -> Optional[str]:
    if v is None:
        return None
    if isinstance(v, UserRole):
        return v.value
    text_val = str(v).strip().upper()
    if text_val in {r.value for r in UserRole} or text_val in ROLE_PRESET_MAP:
        return text_val
    raise ValueError(f"Vai trò '{v}' không hợp lệ.")


class AllowedStoreItem(BaseModel):
    model_config = ConfigDict(from_attributes=True)

    id: str
    code: str
    name: str
    is_primary: bool = False


class UserBase(BaseModel):
    username: str = Field(..., min_length=3, max_length=50, description="Tên đăng nhập")
    email: EmailStr = Field(..., description="Email người dùng")
    full_name: str = Field(..., min_length=2, max_length=100, description="Họ và tên")
    phone_number: Optional[str] = Field(None, max_length=20, description="Số điện thoại")
    role: str = Field(default=UserRole.STAFF.value, description="Vai trò người dùng trong hệ thống")
    store_id: Optional[str] = Field(None, description="Mã chi nhánh được phân công (nếu có)")

    @field_validator("role", mode="before")
    @classmethod
    def validate_role_value(cls, v: Any) -> str:
        normalized = _normalize_role_input(v)
        return normalized or UserRole.STAFF.value


class UserCreate(UserBase):
    password: str = Field(..., min_length=8, max_length=72, description="Mật khẩu (tối thiểu 8 ký tự)")
    role_code: Optional[str] = Field(None, description="Mã vai trò RBAC v2")
    store_scope: Optional[str] = Field(None, description="ALL_STORES | SELECTED_STORES | UNASSIGNED")
    store_ids: Optional[List[str]] = Field(None, description="Danh sách ID chi nhánh được gán")
    primary_store_id: Optional[str] = Field(None, description="ID chi nhánh chính")
    needs_scope_review: bool = Field(default=False)
    assignment_note: Optional[str] = Field(None, max_length=255)

    @field_validator("role_code", mode="before")
    @classmethod
    def validate_role_code(cls, v: Any) -> Optional[str]:
        if v is None:
            return None
        val = str(v).strip().upper()
        if val not in ROLE_PRESET_MAP:
            raise ValueError(f"Mã vai trò RBAC v2 '{v}' không hợp lệ.")
        return val

    @field_validator("password")
    @classmethod
    def check_password_policy(cls, v: str) -> str:
        return validate_password_policy(v)


class UserUpdate(BaseModel):
    email: Optional[EmailStr] = Field(None, description="Email người dùng")
    full_name: Optional[str] = Field(None, min_length=2, max_length=100)
    phone_number: Optional[str] = Field(None, max_length=20)
    role: Optional[str] = None
    role_code: Optional[str] = None
    store_id: Optional[str] = None
    store_scope: Optional[str] = None
    store_ids: Optional[List[str]] = None
    primary_store_id: Optional[str] = None
    is_active: Optional[bool] = None
    portal_disabled: Optional[bool] = None
    needs_scope_review: Optional[bool] = None
    assignment_note: Optional[str] = Field(None, max_length=255)
    password: Optional[str] = Field(None, min_length=8, max_length=72)
    reason: Optional[str] = Field(None, max_length=500)

    @field_validator("role", mode="before")
    @classmethod
    def validate_role_value(cls, v: Any) -> Optional[str]:
        return _normalize_role_input(v)

    @field_validator("role_code", mode="before")
    @classmethod
    def validate_role_code(cls, v: Any) -> Optional[str]:
        if v is None:
            return None
        val = str(v).strip().upper()
        if val not in ROLE_PRESET_MAP:
            raise ValueError(f"Mã vai trò RBAC v2 '{v}' không hợp lệ.")
        return val

    @field_validator("password")
    @classmethod
    def check_password_policy(cls, v: Optional[str]) -> Optional[str]:
        if v is None:
            return v
        return validate_password_policy(v)


def _safe_orm_attr(obj: Any, attr_name: str, default: Any = None) -> Any:
    """Safely read an attribute from an ORM model without triggering detached lazy loads."""
    try:
        insp = sa_inspect(obj)
        if attr_name in insp.unloaded:
            return default
    except Exception:
        pass
    return getattr(obj, attr_name, default)


class UserResponse(BaseModel):
    model_config = ConfigDict(from_attributes=True)

    id: str
    username: str
    email: str
    full_name: str
    phone_number: Optional[str] = None
    role: str
    role_id: Optional[str] = None
    role_code: Optional[str] = None
    role_name_vi: Optional[str] = None
    role_rank: Optional[int] = None
    store_id: Optional[str] = None
    store_code: Optional[str] = None
    store_name: Optional[str] = None
    store_scope: str = "UNASSIGNED"
    auth_source: str = "LOCAL"
    authz_version: int = 1
    needs_scope_review: bool = False
    assignment_note: Optional[str] = None
    portal_disabled: bool = False
    is_active: bool
    is_superuser: bool = False
    failed_login_attempts: int = 0
    locked_until: Optional[datetime] = None
    allowed_stores: List[AllowedStoreItem] = Field(default_factory=list)
    route_overrides: Dict[str, str] = Field(default_factory=dict)
    primary_store_code: Optional[str] = None
    default_route: Optional[str] = None
    last_login_at: Optional[datetime] = None
    created_at: Optional[datetime] = None
    updated_at: Optional[datetime] = None

    @model_validator(mode="before")
    @classmethod
    def _coerce_orm_user(cls, data: Any) -> Any:
        if isinstance(data, dict):
            return data
        if not hasattr(data, "id") or not hasattr(data, "username"):
            return data

        raw_role = getattr(data, "role", UserRole.STAFF.value)
        role_str = raw_role.value if isinstance(raw_role, UserRole) else str(raw_role or UserRole.STAFF.value)

        store_obj = _safe_orm_attr(data, "store", None)
        store_id = getattr(data, "store_id", None)
        store_code = getattr(store_obj, "code", None) if store_obj is not None else None
        store_name = getattr(store_obj, "name", None) if store_obj is not None else None

        rbac_role = _safe_orm_attr(data, "rbac_role", None)
        role_id = getattr(data, "role_id", None)
        if rbac_role is not None:
            role_code = getattr(rbac_role, "code", None)
            role_name_vi = getattr(rbac_role, "name_vi", None)
            role_rank = getattr(rbac_role, "role_rank", None)
            default_route = getattr(rbac_role, "default_route", None)
        else:
            mapped_code = map_legacy_role_to_v2_code(
                role_str,
                store_id=store_id,
                is_superuser=bool(getattr(data, "is_superuser", False)),
            )
            preset = ROLE_PRESET_MAP.get(mapped_code) if mapped_code else None
            role_code = preset.code if preset else (
                "READ_ONLY" if role_str == "READ_ONLY" else None
            )
            role_name_vi = preset.name_vi if preset else (
                "Chỉ xem (Legacy)" if role_str == "READ_ONLY" else None
            )
            role_rank = preset.role_rank if preset else (10 if role_str == "READ_ONLY" else None)
            default_route = preset.default_route if preset else (
                "/admin/orders" if role_str == "READ_ONLY" else None
            )

        assigned_stores_rel = _safe_orm_attr(data, "assigned_stores", None)
        allowed_stores: List[Dict[str, Any]] = []
        primary_store_code: Optional[str] = None

        if assigned_stores_rel:
            for us in assigned_stores_rel:
                st = _safe_orm_attr(us, "store", None)
                if st is not None:
                    is_prim = bool(getattr(us, "is_primary", False))
                    allowed_stores.append(
                        {
                            "id": st.id,
                            "code": st.code,
                            "name": st.name,
                            "is_primary": is_prim,
                        }
                    )
                    if is_prim and primary_store_code is None:
                        primary_store_code = st.code
            if primary_store_code is None and allowed_stores:
                primary_store_code = allowed_stores[0]["code"]
        elif store_obj is not None and store_id is not None:
            allowed_stores.append(
                {
                    "id": store_obj.id,
                    "code": store_obj.code,
                    "name": store_obj.name,
                    "is_primary": True,
                }
            )
            primary_store_code = store_obj.code

        raw_scope = getattr(data, "store_scope", None)
        if not raw_scope:
            if role_code in ("SUPER_ADMIN", "HEAD_OFFICE_MANAGER", "CS_DISPATCHER", "FINANCE_AUDITOR", "MARKETING_OPS"):
                store_scope = "ALL_STORES"
            elif allowed_stores or store_id:
                store_scope = "SELECTED_STORES"
            else:
                store_scope = "UNASSIGNED"
        else:
            store_scope = str(raw_scope)

        if store_scope == "UNASSIGNED":
            default_route = "/admin/onboarding-pending"

        route_overrides_rel = _safe_orm_attr(data, "route_overrides", None)
        route_overrides_map: Dict[str, str] = {}
        if route_overrides_rel:
            for uo in route_overrides_rel:
                rk = getattr(uo, "route_key", None)
                eff = getattr(uo, "effect", None)
                if rk and eff:
                    route_overrides_map[str(rk)] = str(eff).upper()

        return {
            "id": data.id,
            "username": data.username,
            "email": data.email,
            "full_name": data.full_name,
            "phone_number": getattr(data, "phone_number", None),
            "role": role_str,
            "role_id": role_id,
            "role_code": role_code,
            "role_name_vi": role_name_vi,
            "role_rank": role_rank,
            "store_id": store_id,
            "store_code": store_code or primary_store_code,
            "store_name": store_name,
            "store_scope": store_scope,
            "auth_source": getattr(data, "auth_source", None) or "LOCAL",
            "authz_version": int(getattr(data, "authz_version", None) or 1),
            "needs_scope_review": bool(getattr(data, "needs_scope_review", False) or False),
            "assignment_note": getattr(data, "assignment_note", None),
            "portal_disabled": bool(getattr(data, "portal_disabled", False) or False),
            "is_active": bool(getattr(data, "is_active", True)),
            "is_superuser": bool(getattr(data, "is_superuser", False) or False),
            "failed_login_attempts": int(getattr(data, "failed_login_attempts", 0) or 0),
            "locked_until": getattr(data, "locked_until", None),
            "allowed_stores": allowed_stores,
            "route_overrides": route_overrides_map,
            "primary_store_code": primary_store_code,
            "default_route": default_route or "/admin",
            "last_login_at": getattr(data, "last_login_at", None),
            "created_at": getattr(data, "created_at", None),
            "updated_at": getattr(data, "updated_at", None),
        }


class AuditSecurityLogResponse(BaseModel):
    model_config = ConfigDict(from_attributes=True)

    id: str
    user_id: Optional[str] = None
    username: Optional[str] = None
    event_type: str
    ip_address: Optional[str] = None
    user_agent: Optional[str] = None
    details: Optional[str] = None
    created_at: Optional[datetime] = None
