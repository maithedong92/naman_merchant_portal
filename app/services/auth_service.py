import json
import logging
import secrets
from datetime import datetime, timedelta, timezone
from typing import Any, Dict, List, Optional, Tuple

from sqlalchemy import and_, delete, desc, func, or_, select
from sqlalchemy.orm import selectinload
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.config import get_settings
from app.core.exceptions import (
    BadRequestError,
    ConflictError,
    ForbiddenError,
    NotFoundError,
    UnauthorizedError,
    ValidationError,
)
from app.core.rbac import (
    ROLE_PRESET_MAP,
    ensure_rbac_seeded,
    map_legacy_role_to_v2_code,
)
from app.core.security import (
    create_access_token,
    create_refresh_token,
    decode_token,
    hash_password,
    hash_token,
    verify_password,
)
from app.models.base import generate_uuid
from app.models.rbac import Role, UserStore
from app.models.store import Store
from app.models.user import AuditSecurityLog, RefreshToken, User, UserRole
from app.schemas.auth import TokenResponse
from app.schemas.user import UserCreate, UserResponse, UserUpdate

logger = logging.getLogger("naman_portal.auth_service")
settings = get_settings()


class AuthService:
    """Service handling pure PostgreSQL User Authentication, Token Lifecycle, RBAC, and Security Auditing."""

    def close(self) -> None:
        """No-op kept for clean application shutdown compatibility."""
        return None

    async def _revoke_all_refresh_tokens(
        self,
        db: AsyncSession,
        user_id: str,
        now: datetime,
    ) -> None:
        """Mark all unrevoked refresh tokens belonging to a user as revoked."""
        stmt = select(RefreshToken).where(
            RefreshToken.user_id == user_id,
            RefreshToken.revoked_at.is_(None),
        )
        result = await db.execute(stmt)
        for tok in result.scalars().all():
            tok.revoked_at = now

    async def log_security_event(
        self,
        db: AsyncSession,
        event_type: str,
        user_id: Optional[str] = None,
        username: Optional[str] = None,
        ip_address: Optional[str] = None,
        user_agent: Optional[str] = None,
        details: Optional[dict] = None,
    ) -> None:
        """Helper to write audit security log entries asynchronously."""
        try:
            log_entry = AuditSecurityLog(
                user_id=user_id,
                username=username,
                event_type=event_type,
                ip_address=ip_address,
                user_agent=user_agent,
                details=json.dumps(details, ensure_ascii=False) if details else None,
            )
            db.add(log_entry)
            await db.flush()
        except Exception as e:
            logger.error(f"Lỗi khi ghi nhật ký bảo mật: {str(e)}")

    async def authenticate_user(
        self,
        db: AsyncSession,
        username_or_email: str,
        password: str,
        ip_address: Optional[str] = None,
        user_agent: Optional[str] = None,
    ) -> Tuple[User, TokenResponse]:
        """
        Authenticate user credentials strictly by username in PostgreSQL `users` table
        with brute-force lockout protection, legacy hash auto-upgrade, and rotating refresh tokens.
        """
        now = datetime.now(timezone.utc)
        ident = username_or_email.strip()

        stmt = (
            select(User)
            .where(func.lower(User.username) == ident.lower())
            .options(selectinload(User.store))
            .with_for_update()
        )
        user = (await db.execute(stmt)).scalar_one_or_none()

        if not user:
            verify_password(
                "fake_password_dummy",
                "$2b$12$e8YQ3d1hB5u7.wF36wGjveU78cT0fK5G3uB7G1YvD.Zq2hI4uX3Xy",
            )
            await self.log_security_event(
                db=db,
                event_type="LOGIN_FAILED",
                username=ident,
                ip_address=ip_address,
                user_agent=user_agent,
                details={"reason": "USER_NOT_FOUND"},
            )
            await db.commit()
            raise UnauthorizedError("Tên đăng nhập hoặc mật khẩu không chính xác.")

        # Check account lockout
        if user.locked_until and user.locked_until > now:
            remaining_mins = int((user.locked_until - now).total_seconds() // 60) + 1
            await self.log_security_event(
                db=db,
                event_type="LOGIN_BLOCKED_LOCKED",
                user_id=user.id,
                username=user.username,
                ip_address=ip_address,
                user_agent=user_agent,
                details={"remaining_minutes": remaining_mins},
            )
            await db.commit()
            raise UnauthorizedError(
                f"Tài khoản đang bị tạm khóa do nhập sai mật khẩu quá nhiều lần. Vui lòng thử lại sau {remaining_mins} phút."
            )

        # Check active status and portal_disabled
        if not user.is_active or getattr(user, "portal_disabled", False):
            await self.log_security_event(
                db=db,
                event_type="LOGIN_BLOCKED_INACTIVE",
                user_id=user.id,
                username=user.username,
                ip_address=ip_address,
                user_agent=user_agent,
                details={"portal_disabled": bool(getattr(user, "portal_disabled", False))},
            )
            await db.commit()
            if getattr(user, "portal_disabled", False):
                raise UnauthorizedError("Tài khoản đã bị vô hiệu hóa trên cổng Portal.")
            raise UnauthorizedError("Tài khoản nhân sự đã ngừng kích hoạt trên hệ thống Nam An Portal.")

        target_hash = str(user.hashed_password or "")
        if not verify_password(password, target_hash):
            user.failed_login_attempts += 1
            is_locked = False
            if user.failed_login_attempts >= settings.MAX_FAILED_LOGIN_ATTEMPTS:
                user.locked_until = now + timedelta(minutes=settings.ACCOUNT_LOCKOUT_MINUTES)
                is_locked = True
                await self.log_security_event(
                    db=db,
                    event_type="ACCOUNT_LOCKED",
                    user_id=user.id,
                    username=user.username,
                    ip_address=ip_address,
                    user_agent=user_agent,
                    details={
                        "failed_attempts": user.failed_login_attempts,
                        "lockout_minutes": settings.ACCOUNT_LOCKOUT_MINUTES,
                    },
                )
            else:
                await self.log_security_event(
                    db=db,
                    event_type="LOGIN_FAILED",
                    user_id=user.id,
                    username=user.username,
                    ip_address=ip_address,
                    user_agent=user_agent,
                    details={"failed_attempts": user.failed_login_attempts},
                )
            await db.commit()

            if is_locked:
                raise UnauthorizedError(
                    f"Bạn đã nhập sai mật khẩu {user.failed_login_attempts} lần. Tài khoản tạm thời bị khóa trong {settings.ACCOUNT_LOCKOUT_MINUTES} phút."
                )
            raise UnauthorizedError("Tên đăng nhập hoặc mật khẩu không chính xác.")

        # Successful login: reset failed attempts & lockout
        user.failed_login_attempts = 0
        user.locked_until = None
        user.last_login_at = now
        if target_hash and not target_hash.strip().startswith("$2"):
            user.hashed_password = hash_password(password)

        # Generate access and refresh tokens
        token_payload = {
            "sub": user.id,
            "username": user.username,
            "role": user.role,
            "store_id": user.store_id,
            "store_code": user.store_code,
            "is_superuser": user.is_superuser,
            "ver": int(getattr(user, "token_version", 0) or 0),
        }
        access_token, access_exp = create_access_token(token_payload)
        refresh_raw, refresh_hash, refresh_exp = create_refresh_token({"sub": user.id})

        refresh_token_record = RefreshToken(
            user_id=user.id,
            token_hash=refresh_hash,
            expires_at=refresh_exp,
            ip_address=ip_address,
            user_agent=user_agent,
        )
        db.add(refresh_token_record)

        await self.log_security_event(
            db=db,
            event_type="LOGIN_SUCCESS",
            user_id=user.id,
            username=user.username,
            ip_address=ip_address,
            user_agent=user_agent,
        )

        await db.commit()
        await db.refresh(user)

        expires_in = int((access_exp - now).total_seconds())
        token_response = TokenResponse(
            access_token=access_token,
            refresh_token=refresh_raw,
            token_type="bearer",
            expires_in=expires_in,
            user=UserResponse.model_validate(user),
        )
        return user, token_response

    async def refresh_access_token(
        self,
        db: AsyncSession,
        refresh_token_str: str,
        ip_address: Optional[str] = None,
        user_agent: Optional[str] = None,
    ) -> TokenResponse:
        """
        Validate and rotate refresh token against PostgreSQL users.
        Revokes old refresh token and issues a new access/refresh pair.
        """
        now = datetime.now(timezone.utc)

        payload = decode_token(refresh_token_str)
        if payload.get("type") != "refresh":
            raise UnauthorizedError("Token cung cấp không phải là Refresh Token hợp lệ.")

        user_id = payload.get("sub")
        if not user_id:
            raise UnauthorizedError("Payload token không chứa mã người dùng.")

        hashed = hash_token(refresh_token_str)
        stmt = select(RefreshToken).where(RefreshToken.token_hash == hashed).with_for_update()
        token_record = (await db.execute(stmt)).scalar_one_or_none()

        if not token_record:
            await self.log_security_event(
                db=db,
                event_type="REFRESH_TOKEN_FAILED",
                user_id=user_id,
                ip_address=ip_address,
                user_agent=user_agent,
                details={"reason": "TOKEN_NOT_FOUND_IN_DB"},
            )
            await db.commit()
            raise UnauthorizedError("Refresh token không tồn tại hoặc đã bị hủy bỏ.")

        if token_record.revoked_at is not None:
            await self._revoke_all_refresh_tokens(db, user_id, now)

            user_obj = (
                await db.execute(select(User).where(User.id == user_id).with_for_update())
            ).scalar_one_or_none()
            if user_obj is not None:
                user_obj.token_version = int(getattr(user_obj, "token_version", 0) or 0) + 1

            await self.log_security_event(
                db=db,
                event_type="REFRESH_TOKEN_REUSE_DETECTED",
                user_id=user_id,
                ip_address=ip_address,
                user_agent=user_agent,
                details={"reason": "REVOKED_TOKEN_PRESENTED_ALL_SESSIONS_INVALIDATED"},
            )
            await db.commit()
            raise UnauthorizedError(
                "Phát hiện hành vi tái sử dụng Refresh Token đã bị thu hồi. Toàn bộ phiên đăng nhập đã bị vô hiệu để đảm bảo an toàn."
            )

        if token_record.expires_at <= now:
            token_record.revoked_at = now
            await db.commit()
            raise UnauthorizedError("Refresh token đã hết hạn sử dụng. Vui lòng đăng nhập lại.")

        user = (
            await db.execute(select(User).where(User.id == user_id).options(selectinload(User.store)))
        ).scalar_one_or_none()

        if not user or not user.is_active or getattr(user, "portal_disabled", False):
            token_record.revoked_at = now
            await db.commit()
            raise UnauthorizedError("Người dùng không tồn tại hoặc đã bị vô hiệu hóa.")

        token_record.revoked_at = now

        token_payload = {
            "sub": user.id,
            "username": user.username,
            "role": user.role,
            "store_id": user.store_id,
            "store_code": user.store_code,
            "is_superuser": user.is_superuser,
            "ver": int(getattr(user, "token_version", 0) or 0),
        }
        new_access_token, access_exp = create_access_token(token_payload)
        new_refresh_raw, new_refresh_hash, new_refresh_exp = create_refresh_token({"sub": user.id})

        db.add(
            RefreshToken(
                user_id=user.id,
                token_hash=new_refresh_hash,
                expires_at=new_refresh_exp,
                ip_address=ip_address,
                user_agent=user_agent,
            )
        )

        await self.log_security_event(
            db=db,
            event_type="REFRESH_TOKEN_SUCCESS",
            user_id=user.id,
            username=user.username,
            ip_address=ip_address,
            user_agent=user_agent,
        )

        await db.commit()
        await db.refresh(user)

        expires_in = int((access_exp - now).total_seconds())
        return TokenResponse(
            access_token=new_access_token,
            refresh_token=new_refresh_raw,
            token_type="bearer",
            expires_in=expires_in,
            user=UserResponse.model_validate(user),
        )

    async def logout_user(
        self,
        db: AsyncSession,
        user: User,
        refresh_token_str: Optional[str] = None,
        ip_address: Optional[str] = None,
        user_agent: Optional[str] = None,
    ) -> None:
        """Revoke a refresh token or all user tokens on logout."""
        now = datetime.now(timezone.utc)

        if refresh_token_str:
            hashed = hash_token(refresh_token_str)
            stmt = select(RefreshToken).where(
                RefreshToken.token_hash == hashed,
                RefreshToken.user_id == user.id,
                RefreshToken.revoked_at.is_(None),
            )
            token = (await db.execute(stmt)).scalar_one_or_none()
            if token:
                token.revoked_at = now
        else:
            await self._revoke_all_refresh_tokens(db, user.id, now)

        user.token_version = int(getattr(user, "token_version", 0) or 0) + 1

        await self.log_security_event(
            db=db,
            event_type="LOGOUT",
            user_id=user.id,
            username=user.username,
            ip_address=ip_address,
            user_agent=user_agent,
        )
        await db.commit()

    async def change_password(
        self,
        db: AsyncSession,
        user: User,
        current_password: str,
        new_password: str,
        ip_address: Optional[str] = None,
        user_agent: Optional[str] = None,
    ) -> None:
        """Change user password in PostgreSQL and invalidate all active refresh sessions."""
        now = datetime.now(timezone.utc)
        locked_user = (
            await db.execute(select(User).where(User.id == user.id).with_for_update())
        ).scalar_one_or_none()
        if not locked_user:
            raise UnauthorizedError("Người dùng không tồn tại trong hệ thống.")
        user = locked_user

        if getattr(user, "auth_source", "LOCAL") == "POPPIES_SYNCED":
            err = BadRequestError(
                "Tài khoản được đồng bộ từ Poppies ERP. Vui lòng đổi mật khẩu trực tiếp trên hệ thống Poppies ERP."
            )
            err.error_code = "POPPIES_PASSWORD_MANAGED_EXTERNALLY"
            raise err

        if user.locked_until and user.locked_until > now:
            remaining_mins = int((user.locked_until - now).total_seconds() // 60) + 1
            await self.log_security_event(
                db=db,
                event_type="PASSWORD_CHANGE_BLOCKED_LOCKED",
                user_id=user.id,
                username=user.username,
                ip_address=ip_address,
                user_agent=user_agent,
                details={"remaining_minutes": remaining_mins},
            )
            await db.commit()
            raise UnauthorizedError(
                f"Tài khoản đang bị tạm khóa do nhập sai mật khẩu quá nhiều lần. Vui lòng thử lại sau {remaining_mins} phút."
            )

        if not verify_password(current_password, str(user.hashed_password or "")):
            user.failed_login_attempts = int(getattr(user, "failed_login_attempts", 0) or 0) + 1
            is_locked = False
            if user.failed_login_attempts >= settings.MAX_FAILED_LOGIN_ATTEMPTS:
                user.locked_until = now + timedelta(minutes=settings.ACCOUNT_LOCKOUT_MINUTES)
                is_locked = True
                await self.log_security_event(
                    db=db,
                    event_type="ACCOUNT_LOCKED",
                    user_id=user.id,
                    username=user.username,
                    ip_address=ip_address,
                    user_agent=user_agent,
                    details={
                        "reason": "INCORRECT_CURRENT_PASSWORD",
                        "failed_attempts": user.failed_login_attempts,
                        "lockout_minutes": settings.ACCOUNT_LOCKOUT_MINUTES,
                    },
                )
            else:
                await self.log_security_event(
                    db=db,
                    event_type="PASSWORD_CHANGE_FAILED",
                    user_id=user.id,
                    username=user.username,
                    ip_address=ip_address,
                    user_agent=user_agent,
                    details={
                        "reason": "INCORRECT_CURRENT_PASSWORD",
                        "failed_attempts": user.failed_login_attempts,
                    },
                )
            await db.commit()
            if is_locked:
                raise UnauthorizedError(
                    f"Bạn đã nhập sai mật khẩu {user.failed_login_attempts} lần. Tài khoản tạm thời bị khóa trong {settings.ACCOUNT_LOCKOUT_MINUTES} phút."
                )
            raise ValidationError("Mật khẩu hiện tại không chính xác.")

        if current_password == new_password:
            raise ValidationError("Mật khẩu mới không được trùng với mật khẩu hiện tại.")

        user.hashed_password = hash_password(new_password)
        user.failed_login_attempts = 0
        user.locked_until = None
        user.token_version = int(getattr(user, "token_version", 0) or 0) + 1

        await self._revoke_all_refresh_tokens(db, user.id, now)

        await self.log_security_event(
            db=db,
            event_type="PASSWORD_CHANGED",
            user_id=user.id,
            username=user.username,
            ip_address=ip_address,
            user_agent=user_agent,
        )
        await db.commit()

    # ==========================================================================
    # User Management CRUD (Admin / Supervisor)
    # ==========================================================================

    async def create_user(
        self,
        db: AsyncSession,
        user_in: UserCreate,
        actor_user: Optional[User] = None,
        commit: bool = True,
    ) -> User:
        """Create a new portal user in PostgreSQL."""
        normalized_username = user_in.username.strip()
        normalized_email = user_in.email.strip().lower()

        check_user = await db.execute(
            select(User).where(func.lower(User.username) == normalized_username.lower())
        )
        if check_user.scalar_one_or_none():
            raise ConflictError(f"Tên đăng nhập '{normalized_username}' đã tồn tại trong hệ thống.")

        check_email = await db.execute(
            select(User).where(func.lower(User.email) == normalized_email)
        )
        if check_email.scalar_one_or_none():
            raise ConflictError(f"Email '{user_in.email}' đã được đăng ký cho tài khoản khác.")

        max_stores = int(getattr(settings, "RBAC_MAX_STORES_PER_USER", 1) or 1)
        raw_store_ids = getattr(user_in, "store_ids", None)
        if raw_store_ids is not None:
            requested_store_ids = list(
                dict.fromkeys(str(sid).strip() for sid in raw_store_ids if str(sid or "").strip())
            )
            if len(requested_store_ids) > max_stores:
                raise BadRequestError(
                    f"Ở giai đoạn hiện tại, mỗi tài khoản chỉ được gán tối đa {max_stores} chi nhánh."
                )
        elif user_in.store_id:
            requested_store_ids = [str(user_in.store_id).strip()]
        else:
            requested_store_ids = []

        for sid in requested_store_ids:
            store_res = await db.execute(select(Store).where(Store.id == sid))
            if not store_res.scalar_one_or_none():
                raise NotFoundError("Store", sid)

        explicit_primary = getattr(user_in, "primary_store_id", None)
        if explicit_primary:
            explicit_primary = str(explicit_primary).strip()
            if requested_store_ids and explicit_primary not in requested_store_ids:
                raise BadRequestError("Chi nhánh chính (primary_store_id) phải nằm trong danh sách store_ids.")
            primary_store_id: Optional[str] = explicit_primary
        elif user_in.store_id and str(user_in.store_id).strip() in requested_store_ids:
            primary_store_id = str(user_in.store_id).strip()
        elif requested_store_ids:
            primary_store_id = requested_store_ids[0]
        else:
            primary_store_id = None

        role_ids_by_code = await ensure_rbac_seeded(db)
        role_val = user_in.role.value if isinstance(user_in.role, UserRole) else str(user_in.role)
        requested_role_code = getattr(user_in, "role_code", None)
        if requested_role_code:
            requested_code_clean = str(requested_role_code).strip().upper()
            role_row = (
                await db.execute(select(Role).where(Role.code == requested_code_clean))
            ).scalar_one_or_none()
            if role_row is None:
                raise BadRequestError(f"Vai trò '{requested_code_clean}' không tồn tại.")
            v2_role_code: Optional[str] = role_row.code
            legacy_role_val = (
                ROLE_PRESET_MAP[v2_role_code].legacy_role
                if v2_role_code in ROLE_PRESET_MAP
                else UserRole.STAFF.value
            )
        else:
            if role_val in ROLE_PRESET_MAP:
                v2_role_code = role_val
                legacy_role_val = ROLE_PRESET_MAP[v2_role_code].legacy_role
            else:
                legacy_role_val = role_val
                v2_role_code = map_legacy_role_to_v2_code(
                    legacy_role_val,
                    store_id=primary_store_id,
                    is_superuser=(legacy_role_val == UserRole.SUPER_ADMIN.value),
                )
            role_row = (
                (await db.execute(select(Role).where(Role.code == v2_role_code))).scalar_one_or_none()
                if v2_role_code
                else None
            )

        if role_row is not None:
            if not bool(role_row.is_active):
                err = BadRequestError(f"Vai trò '{role_row.code}' hiện chưa được kích hoạt.")
                err.error_code = "INACTIVE_ROLE"
                raise err

            allowed_scopes = list(role_row.allowed_scopes or [])
            if getattr(user_in, "store_scope", None):
                resolved_scope = str(user_in.store_scope).strip().upper()
            elif "ALL_STORES" in allowed_scopes:
                resolved_scope = "ALL_STORES"
            elif requested_store_ids:
                resolved_scope = "SELECTED_STORES"
            else:
                resolved_scope = "UNASSIGNED"

            if resolved_scope not in ("ALL_STORES", "SELECTED_STORES", "UNASSIGNED"):
                raise BadRequestError(f"store_scope '{resolved_scope}' không hợp lệ.")
            if resolved_scope not in allowed_scopes:
                raise BadRequestError(
                    f"Vai trò '{role_row.code}' không hỗ trợ phạm vi chi nhánh '{resolved_scope}' (cho phép: {', '.join(allowed_scopes)})."
                )
            if resolved_scope == "SELECTED_STORES":
                if len(requested_store_ids) < 1:
                    raise BadRequestError("Phạm vi SELECTED_STORES yêu cầu chọn ít nhất 1 chi nhánh.")
                if len(requested_store_ids) > max_stores:
                    raise BadRequestError(
                        f"Ở giai đoạn hiện tại, mỗi tài khoản chỉ được gán tối đa {max_stores} chi nhánh."
                    )
            elif len(requested_store_ids) > 0:
                raise BadRequestError(
                    f"Phạm vi {resolved_scope} không được phép gán danh sách chi nhánh."
                )
            role_id: Optional[str] = role_row.id
        else:
            role_id = role_ids_by_code.get(v2_role_code) if v2_role_code else None
            if getattr(user_in, "store_scope", None):
                resolved_scope = str(user_in.store_scope).strip().upper()
            elif requested_store_ids:
                resolved_scope = "SELECTED_STORES"
            else:
                resolved_scope = "UNASSIGNED"

        new_user_id = generate_uuid()
        user = User(
            id=new_user_id,
            username=normalized_username,
            email=normalized_email,
            hashed_password=hash_password(user_in.password),
            full_name=user_in.full_name.strip(),
            phone_number=user_in.phone_number.strip() if user_in.phone_number else None,
            role=legacy_role_val,
            role_id=role_id,
            store_id=primary_store_id if resolved_scope == "SELECTED_STORES" else None,
            store_scope=resolved_scope,
            auth_source="LOCAL",
            authz_version=1,
            needs_scope_review=bool(getattr(user_in, "needs_scope_review", False)),
            assignment_note=getattr(user_in, "assignment_note", None),
            is_active=True,
            portal_disabled=False,
            is_superuser=(v2_role_code == "SUPER_ADMIN" or legacy_role_val == UserRole.SUPER_ADMIN.value),
        )
        db.add(user)
        await db.flush()
        if resolved_scope == "SELECTED_STORES" and requested_store_ids:
            for sid in requested_store_ids:
                db.add(
                    UserStore(
                        user_id=new_user_id,
                        store_id=sid,
                        is_primary=(sid == primary_store_id),
                        created_by=actor_user.id if actor_user else None,
                    )
                )
            await db.flush()
        await self.log_security_event(
            db=db,
            event_type="USER_CREATED",
            user_id=user.id,
            username=user.username,
            details={
                "role": user.role,
                "store_id": user.store_id,
                "created_by": actor_user.username if actor_user else None,
            },
        )
        if commit:
            await db.commit()
        else:
            await db.flush()
        await db.refresh(user)
        logger.info(f"Đã tạo người dùng mới: {user.username} ({user.role})")
        return user

    async def list_users(
        self,
        db: AsyncSession,
        role: Optional[Any] = None,
        store_id: Optional[str] = None,
        store_code: Optional[str] = None,
        search: Optional[str] = None,
        is_active: Optional[bool] = None,
        page: int = 1,
        page_size: int = 50,
    ) -> Tuple[List[User], int]:
        """List users with filtering and pagination."""
        query = select(User).options(selectinload(User.store))
        if role:
            role_val = role.value if isinstance(role, UserRole) else str(role)
            query = query.where(User.role == role_val)
        if store_id:
            query = query.where(User.store_id == store_id)
        if store_code:
            query = query.join(User.store).where(Store.code == store_code)
        if is_active is not None:
            query = query.where(User.is_active == is_active)
        if search:
            search_pattern = f"%{search.strip()}%"
            query = query.where(
                or_(
                    User.username.ilike(search_pattern),
                    User.full_name.ilike(search_pattern),
                    User.email.ilike(search_pattern),
                    User.phone_number.ilike(search_pattern),
                )
            )

        count_query = select(func.count()).select_from(query.subquery())
        total = (await db.execute(count_query)).scalar() or 0

        offset = (page - 1) * page_size
        stmt = query.order_by(desc(User.created_at)).offset(offset).limit(page_size)
        result = await db.execute(stmt)
        return list(result.scalars().all()), total

    async def get_user_by_id(self, db: AsyncSession, user_id: str) -> User:
        """Fetch user by primary ID."""
        stmt = select(User).where(User.id == user_id).options(selectinload(User.store))
        user = (await db.execute(stmt)).scalar_one_or_none()
        if not user:
            raise NotFoundError("User", user_id)
        return user

    async def update_user(
        self,
        db: AsyncSession,
        user_id: str,
        user_in: UserUpdate,
        actor_user: Optional[User] = None,
        commit: bool = True,
    ) -> User:
        """Update user profile, RBAC permissions, or reset password in PostgreSQL."""
        stmt = (
            select(User)
            .where(User.id == user_id)
            .options(selectinload(User.store))
            .with_for_update()
        )
        user = (await db.execute(stmt)).scalar_one_or_none()
        if not user:
            raise NotFoundError("User", user_id)

        fields_set = getattr(user_in, "model_fields_set", set())
        is_poppies_synced = (getattr(user, "auth_source", "LOCAL") == "POPPIES_SYNCED")

        # POPPIES_SYNCED lifecycle & credential ownership guards
        if is_poppies_synced:
            if "is_active" in fields_set or user_in.is_active is not None:
                err = ConflictError(
                    "Trạng thái kích hoạt (is_active) của tài khoản Poppies được quản lý tự động từ Poppies ERP. "
                    "Vui lòng dùng portal_disabled để chặn/mở chặn truy cập Portal."
                )
                err.error_code = "POPPIES_LIFECYCLE_MANAGED"
                raise err

            if user_in.password:
                err = BadRequestError(
                    "Mật khẩu của tài khoản Poppies được quản lý bên ngoài trên Poppies ERP."
                )
                err.error_code = "POPPIES_PASSWORD_MANAGED_EXTERNALLY"
                raise err

            profile_override = False
            if user_in.email is not None and user_in.email.strip().lower() != str(user.email or "").strip().lower():
                profile_override = True
            if user_in.full_name is not None and user_in.full_name.strip() != str(user.full_name or "").strip():
                profile_override = True
            if "phone_number" in fields_set:
                incoming_phone = user_in.phone_number.strip() if user_in.phone_number else None
                if incoming_phone != user.phone_number:
                    profile_override = True
            if profile_override:
                err = BadRequestError(
                    "Hồ sơ cá nhân (tên, email, SĐT) của tài khoản Poppies được đồng bộ 1 chiều từ Poppies ERP."
                )
                err.error_code = "POPPIES_PROFILE_MANAGED_EXTERNALLY"
                raise err

        incoming_role_val = (
            user_in.role.value if isinstance(user_in.role, UserRole) else user_in.role
        )
        incoming_role_code = getattr(user_in, "role_code", None)
        if incoming_role_code and incoming_role_code in ROLE_PRESET_MAP:
            target_is_sa = (incoming_role_code == "SUPER_ADMIN")
        elif incoming_role_val is not None:
            target_is_sa = (incoming_role_val == UserRole.SUPER_ADMIN.value)
        else:
            target_is_sa = None

        if actor_user is not None and actor_user.id == user.id:
            if (
                user_in.is_active is False
                or getattr(user_in, "portal_disabled", None) is True
                or (target_is_sa is False)
            ):
                raise ForbiddenError(
                    "Không thể tự vô hiệu hóa hoặc tự hạ quyền tài khoản của chính mình."
                )

        sa_role_id = (
            await db.execute(select(Role.id).where(Role.code == "SUPER_ADMIN"))
        ).scalar_one_or_none()

        if user.role_id is not None:
            target_is_currently_sa = bool(sa_role_id is not None and user.role_id == sa_role_id)
        else:
            target_is_currently_sa = bool(user.is_superuser or user.role == UserRole.SUPER_ADMIN.value)

        is_target_super_admin = bool(
            user.is_active
            and not bool(getattr(user, "portal_disabled", False))
            and target_is_currently_sa
        )
        will_disable = (user_in.is_active is False) or (getattr(user_in, "portal_disabled", None) is True)
        will_demote = (target_is_sa is False)
        if is_target_super_admin and (will_disable or will_demote):
            legacy_sa_cond = and_(
                User.role_id.is_(None),
                or_(
                    User.role == UserRole.SUPER_ADMIN.value,
                    User.is_superuser.is_(True),
                ),
            )
            sa_identity_cond = (
                or_(User.role_id == sa_role_id, legacy_sa_cond)
                if sa_role_id is not None
                else legacy_sa_cond
            )
            other_admins_stmt = select(func.count(User.id)).where(
                User.id != user.id,
                User.is_active.is_(True),
                User.portal_disabled.is_(False),
                sa_identity_cond,
            )
            other_admin_count = (await db.execute(other_admins_stmt)).scalar() or 0
            if other_admin_count == 0:
                raise ConflictError(
                    "Không thể vô hiệu hóa hoặc hạ quyền SUPER_ADMIN đang hoạt động cuối cùng của hệ thống."
                )

        old_role = user.role
        old_role_id = user.role_id
        old_store_id = user.store_id
        old_store_scope = getattr(user, "store_scope", "UNASSIGNED")
        old_is_active = user.is_active
        old_portal_disabled = bool(getattr(user, "portal_disabled", False))

        if not is_poppies_synced:
            if user_in.email is not None and user_in.email.strip().lower() != user.email:
                normalized_email = user_in.email.strip().lower()
                check_email = await db.execute(
                    select(User).where(func.lower(User.email) == normalized_email, User.id != user_id)
                )
                if check_email.scalar_one_or_none():
                    raise ConflictError(f"Email '{user_in.email}' đã được sử dụng bởi người dùng khác.")
                user.email = normalized_email

            if user_in.full_name is not None:
                user.full_name = user_in.full_name.strip()

            if user_in.phone_number is not None:
                user.phone_number = user_in.phone_number.strip() if user_in.phone_number else None

        role_ids_by_code = await ensure_rbac_seeded(db)

        if incoming_role_code and incoming_role_code in ROLE_PRESET_MAP:
            preset = ROLE_PRESET_MAP[incoming_role_code]
            user.role = preset.legacy_role
            user.role_id = role_ids_by_code.get(incoming_role_code)
            user.is_superuser = (incoming_role_code == "SUPER_ADMIN")
            if incoming_role_code in ("SUPER_ADMIN", "HEAD_OFFICE_MANAGER", "CS_DISPATCHER", "MARKETING_OPS", "FINANCE_AUDITOR") and "store_id" not in fields_set:
                user.store_id = None
        elif incoming_role_val is not None:
            user.role = incoming_role_val
            user.is_superuser = (incoming_role_val == UserRole.SUPER_ADMIN.value)
            if (
                incoming_role_val in (UserRole.SUPER_ADMIN.value, UserRole.CS.value, UserRole.HQ_AUDITOR.value)
                and "store_id" not in fields_set
            ):
                user.store_id = None

        if "store_id" in fields_set or user_in.store_id is not None:
            if user_in.store_id:
                store_res = await db.execute(select(Store).where(Store.id == user_in.store_id))
                if not store_res.scalar_one_or_none():
                    raise NotFoundError("Store", user_in.store_id)
                user.store_id = user_in.store_id
            else:
                user.store_id = None

        # Dual-write role_id, store_scope & user_stores when role/store changed
        explicit_store_scope = getattr(user_in, "store_scope", None)
        if not (incoming_role_code and incoming_role_code in ROLE_PRESET_MAP):
            if (
                incoming_role_val is not None
                or "store_id" in fields_set
                or user_in.store_id is not None
                or explicit_store_scope is not None
            ):
                mapped_code = map_legacy_role_to_v2_code(
                    user.role,
                    store_id=user.store_id,
                    is_superuser=bool(user.is_superuser),
                )
                if mapped_code:
                    user.role_id = role_ids_by_code.get(mapped_code)
                    if explicit_store_scope is not None:
                        user.store_scope = str(explicit_store_scope).strip().upper()
                    elif mapped_code in ("SUPER_ADMIN", "HEAD_OFFICE_MANAGER", "CS_DISPATCHER", "MARKETING_OPS", "FINANCE_AUDITOR"):
                        user.store_scope = "ALL_STORES"
                        user.store_id = None
                    elif user.store_id:
                        user.store_scope = "SELECTED_STORES"
                    else:
                        user.store_scope = "UNASSIGNED"
                else:
                    user.role_id = None
                    if explicit_store_scope is not None:
                        user.store_scope = str(explicit_store_scope).strip().upper()
                    else:
                        user.store_scope = "SELECTED_STORES" if user.store_id else "UNASSIGNED"
        else:
            if explicit_store_scope:
                user.store_scope = str(explicit_store_scope).strip().upper()
            elif incoming_role_code in ("SUPER_ADMIN", "HEAD_OFFICE_MANAGER", "CS_DISPATCHER", "MARKETING_OPS", "FINANCE_AUDITOR"):
                user.store_scope = "ALL_STORES"
                user.store_id = None
            elif user.store_id:
                user.store_scope = "SELECTED_STORES"
            else:
                user.store_scope = "UNASSIGNED"

        if getattr(user, "store_scope", "UNASSIGNED") in ("UNASSIGNED", "ALL_STORES"):
            user.store_id = None

        if "needs_scope_review" in fields_set and user_in.needs_scope_review is not None:
            user.needs_scope_review = bool(user_in.needs_scope_review)
        if "assignment_note" in fields_set:
            user.assignment_note = user_in.assignment_note

        if old_store_id != user.store_id or old_store_scope != user.store_scope or old_role_id != user.role_id:
            await db.execute(delete(UserStore).where(UserStore.user_id == user.id))
            await db.flush()
            db.expire(user, ["assigned_stores"])
            if user.store_scope == "SELECTED_STORES" and user.store_id:
                db.add(
                    UserStore(
                        user_id=user.id,
                        store_id=user.store_id,
                        is_primary=True,
                        created_by=actor_user.id if actor_user else None,
                    )
                )

        now = datetime.now(timezone.utc)
        token_revoked = False

        if user_in.is_active is not None:
            if user_in.is_active is False:
                user.is_active = False
                user.portal_disabled = True
                user.token_version = int(getattr(user, "token_version", 0) or 0) + 1
                user.authz_version = int(getattr(user, "authz_version", 1) or 1) + 1
                await self._revoke_all_refresh_tokens(db, user.id, now)
                token_revoked = True
            else:
                user.is_active = True
                user.portal_disabled = False
                user.authz_version = int(getattr(user, "authz_version", 1) or 1) + 1

        if getattr(user_in, "portal_disabled", None) is not None and user_in.is_active is None:
            if user_in.portal_disabled is True:
                user.portal_disabled = True
                if not token_revoked:
                    user.token_version = int(getattr(user, "token_version", 0) or 0) + 1
                    user.authz_version = int(getattr(user, "authz_version", 1) or 1) + 1
                    await self._revoke_all_refresh_tokens(db, user.id, now)
                    token_revoked = True
            else:
                user.portal_disabled = False
                user.authz_version = int(getattr(user, "authz_version", 1) or 1) + 1

        if user_in.password:
            user.hashed_password = hash_password(user_in.password)
            if not token_revoked:
                user.token_version = int(getattr(user, "token_version", 0) or 0) + 1
                await self._revoke_all_refresh_tokens(db, user.id, now)
                token_revoked = True

        if (
            old_role != user.role
            or old_role_id != user.role_id
            or old_store_id != user.store_id
            or old_store_scope != user.store_scope
        ):
            user.authz_version = int(getattr(user, "authz_version", 1) or 1) + 1
            if not token_revoked:
                user.token_version = int(getattr(user, "token_version", 0) or 0) + 1
                await self._revoke_all_refresh_tokens(db, user.id, now)
                token_revoked = True

        changes: Dict[str, Any] = {}
        if old_role != user.role:
            changes["role"] = {"from": old_role, "to": user.role}
        if old_store_id != user.store_id:
            changes["store_id"] = {"from": old_store_id, "to": user.store_id}
        if old_is_active != user.is_active:
            changes["is_active"] = {"from": old_is_active, "to": user.is_active}
        if old_portal_disabled != bool(getattr(user, "portal_disabled", False)):
            changes["portal_disabled"] = {
                "from": old_portal_disabled,
                "to": bool(getattr(user, "portal_disabled", False)),
            }
        if user_in.password:
            changes["password_reset"] = True

        if old_is_active and not user.is_active:
            event_type = "USER_DEACTIVATED"
        elif not old_is_active and user.is_active:
            event_type = "USER_REACTIVATED"
        else:
            event_type = "USER_UPDATED"

        await self.log_security_event(
            db=db,
            event_type=event_type,
            user_id=user.id,
            username=user.username,
            details={
                "changes": changes,
                "portal_disabled": bool(getattr(user, "portal_disabled", False)),
                "updated_by": actor_user.username if actor_user else None,
            },
        )

        if commit:
            await db.commit()
        else:
            await db.flush()
        await db.refresh(user)
        return user

    async def deactivate_user(
        self,
        db: AsyncSession,
        user_id: str,
        actor_user: Optional[User] = None,
        commit: bool = True,
    ) -> User:
        """Deactivate a user account on the portal and revoke all active tokens."""
        return await self.update_user(
            db=db,
            user_id=user_id,
            user_in=UserUpdate(is_active=False),
            actor_user=actor_user,
            commit=commit,
        )

    async def list_security_logs(
        self,
        db: AsyncSession,
        user_id: Optional[str] = None,
        event_type: Optional[str] = None,
        limit: int = 100,
    ) -> List[AuditSecurityLog]:
        """Fetch recent security audit logs."""
        query = select(AuditSecurityLog)
        if user_id:
            query = query.where(AuditSecurityLog.user_id == user_id)
        if event_type:
            query = query.where(AuditSecurityLog.event_type == event_type)

        stmt = query.order_by(desc(AuditSecurityLog.created_at)).limit(limit)
        result = await db.execute(stmt)
        return list(result.scalars().all())

    # ==========================================================================
    # Seed SuperAdmin
    # ==========================================================================

    async def seed_initial_superadmin(self, db: AsyncSession) -> Optional[User]:
        """Startup hook: seed initial SuperAdmin in PostgreSQL if missing and configured."""
        try:
            role_ids_by_code = await ensure_rbac_seeded(db)

            stmt = select(User).where(User.role == UserRole.SUPER_ADMIN.value)
            existing_admin = (await db.execute(stmt)).scalars().first()
            if existing_admin:
                return existing_admin

            stmt_user = select(User).where(User.username == settings.INITIAL_ADMIN_USERNAME)
            if (await db.execute(stmt_user)).scalars().first():
                return None

            if not settings.INITIAL_ADMIN_PASSWORD:
                logger.warning("INITIAL_ADMIN_PASSWORD chưa được cấu hình; bỏ qua bước tạo SuperAdmin mặc định.")
                return None

            admin_user = User(
                id=generate_uuid(),
                username=settings.INITIAL_ADMIN_USERNAME,
                email=settings.INITIAL_ADMIN_EMAIL,
                hashed_password=hash_password(settings.INITIAL_ADMIN_PASSWORD),
                full_name=settings.INITIAL_ADMIN_FULL_NAME,
                role=UserRole.SUPER_ADMIN.value,
                role_id=role_ids_by_code.get("SUPER_ADMIN"),
                store_scope="ALL_STORES",
                auth_source="LOCAL",
                authz_version=1,
                needs_scope_review=False,
                is_active=True,
                portal_disabled=False,
                is_superuser=True,
            )
            db.add(admin_user)
            await db.commit()
            await db.refresh(admin_user)
            logger.info(
                f"✅ Đã tự động tạo tài khoản SuperAdmin mặc định: username='{settings.INITIAL_ADMIN_USERNAME}'"
            )
            return admin_user
        except Exception as e:
            logger.warning(f"Không thể tạo tài khoản SuperAdmin khởi tạo: {str(e)}")
            await db.rollback()
            return None

    async def seed_branch_staff_users(
        self,
        db: AsyncSession,
        default_password: Optional[str] = None,
    ) -> List[dict]:
        """
        Idempotent function that seeds Store Managers and Staff accounts for all Nam An branches.
        """
        from app.services.channel_service import DEFAULT_STORES

        effective_password = default_password or secrets.token_urlsafe(12)
        created_accounts = []
        try:
            role_ids_by_code = await ensure_rbac_seeded(db)
            store_mgr_role_id = role_ids_by_code.get("STORE_MANAGER")
            store_staff_role_id = role_ids_by_code.get("STORE_STAFF")

            for store_data in DEFAULT_STORES:
                code = store_data["code"]
                store = (
                    await db.execute(select(Store).where(Store.code == code))
                ).scalar_one_or_none()
                if not store:
                    store = Store(
                        code=code,
                        name=store_data["name"],
                        address=store_data.get("address"),
                        phone=store_data.get("phone"),
                        is_active=True,
                    )
                    db.add(store)
                    await db.flush()

                mgr_username = f"manager_{code}"
                if not (await db.execute(select(User).where(User.username == mgr_username))).scalar_one_or_none():
                    store_short = store.name.replace("Nam An Market - ", "")
                    mgr_id = generate_uuid()
                    mgr_user = User(
                        id=mgr_id,
                        username=mgr_username,
                        email=f"manager.{code}@namanmarket.com",
                        hashed_password=hash_password(effective_password),
                        full_name=f"Cửa Hàng Trưởng - {store_short}",
                        phone_number=store.phone,
                        role=UserRole.STORE_MANAGER.value,
                        role_id=store_mgr_role_id,
                        store_id=store.id,
                        store_scope="SELECTED_STORES",
                        auth_source="LOCAL",
                        authz_version=1,
                        needs_scope_review=False,
                        is_active=True,
                        portal_disabled=False,
                        is_superuser=False,
                    )
                    db.add(mgr_user)
                    await db.flush()
                    db.add(UserStore(user_id=mgr_id, store_id=store.id, is_primary=True))
                    created_accounts.append({
                        "username": mgr_username,
                        "full_name": mgr_user.full_name,
                        "role": mgr_user.role,
                        "store_code": store.code,
                        "store_name": store.name,
                    })

                staff_username = f"staff_{code}"
                if not (await db.execute(select(User).where(User.username == staff_username))).scalar_one_or_none():
                    store_short = store.name.replace("Nam An Market - ", "")
                    staff_id = generate_uuid()
                    staff_user = User(
                        id=staff_id,
                        username=staff_username,
                        email=f"staff.{code}@namanmarket.com",
                        hashed_password=hash_password(effective_password),
                        full_name=f"Nhân Viên - {store_short}",
                        phone_number=store.phone,
                        role=UserRole.STAFF.value,
                        role_id=store_staff_role_id,
                        store_id=store.id,
                        store_scope="SELECTED_STORES",
                        auth_source="LOCAL",
                        authz_version=1,
                        needs_scope_review=False,
                        is_active=True,
                        portal_disabled=False,
                        is_superuser=False,
                    )
                    db.add(staff_user)
                    await db.flush()
                    db.add(UserStore(user_id=staff_id, store_id=store.id, is_primary=True))
                    created_accounts.append({
                        "username": staff_username,
                        "full_name": staff_user.full_name,
                        "role": staff_user.role,
                        "store_code": store.code,
                        "store_name": store.name,
                    })

            await db.commit()
            logger.info(f"✅ Đã khởi tạo {len(created_accounts)} tài khoản nhân sự chi nhánh mới.")
            return created_accounts
        except Exception as e:
            logger.error(f"Lỗi khi khởi tạo tài khoản nhân viên chi nhánh: {str(e)}")
            await db.rollback()
            raise


auth_service = AuthService()
