"""Backup & Disaster Recovery Monitor Service for Nam An Merchant Portal (UMP).

- Tier 1 (Local): PostgreSQL native pg_dump (-Fc -Z 6) + pg_restore TOC verification + SHA256
  managed by the Windows host watcher script (`scripts/ump_backup_host.py`), communicating via
  atomic file-based IPC in `./data/backups/` (shared with `/app/data/backups`).
- Tier 2 (Offsite Google Drive): Encrypted OAuth credentials stored in PostgreSQL (`backup_configs`,
  Fernet `enc:v1:...`), direct async HTTPS OAuth token test & quota check, and pure-Python `httpx`
  Google Drive v3 Resumable Upload (8 MB chunks) with MD5 + size verification and automated retention.
"""

from __future__ import annotations

import asyncio
import hashlib
import json
import logging
import os
import re
import shutil
import tempfile
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any, Dict, List, Optional, Set, Tuple

import httpx
from cryptography.fernet import InvalidToken
from fastapi import HTTPException, status
from sqlalchemy import select, text as sa_text
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.config import get_settings
from app.core.crypto import ENCRYPTED_PREFIX, decrypt_secret as _core_decrypt_secret, encrypt_secret as _core_encrypt_secret
from app.core.database import AsyncSessionLocal
from app.models.backup import BackupConfig
from app.models.user import AuditSecurityLog
from app.schemas.system import ComponentHealth

logger = logging.getLogger("naman_portal.backup_monitor")

VN_TZ = timezone(timedelta(hours=7))
BACKUP_GDRIVE_CONFIG_KEY = "backup_gdrive_config"
DEFAULT_GDRIVE_REMOTE_FOLDER = "/BACKUP/NAMAN_UMP/postgresql"
MANUAL_BACKUP_COOLDOWN_SECONDS = 300
TELEMETRY_STALE_MINUTES = 15
_GDRIVE_FOLDER_ID_RE = re.compile(r"^[A-Za-z0-9_-]{8,128}$")
_GDRIVE_PATH_SAFE_RE = re.compile(r"^/[A-Za-z0-9_./ -]{1,180}$")

_GDRIVE_UPLOAD_LOCK = asyncio.Lock()
_MANUAL_BG_TASKS: Set[asyncio.Task] = set()


def _backup_root_dir() -> Path:
    env_custom = os.environ.get("BACKUP_ROOT_DIR", "").strip()
    if env_custom:
        return Path(env_custom)
    cfg_custom = (getattr(get_settings(), "BACKUP_ROOT_DIR", "") or "").strip()
    if cfg_custom:
        p = Path(cfg_custom)
        if p.is_absolute():
            return p
        return Path(__file__).resolve().parents[2] / p
    return Path(__file__).resolve().parents[2] / "data" / "backups"


def _state_dir() -> Path:
    d = _backup_root_dir() / "state"
    d.mkdir(parents=True, exist_ok=True)
    return d


def _logs_dir() -> Path:
    d = _backup_root_dir() / "logs"
    d.mkdir(parents=True, exist_ok=True)
    return d


def _local_dumps_dir() -> Path:
    d = _backup_root_dir() / "local"
    d.mkdir(parents=True, exist_ok=True)
    return d


def encrypt_secret(raw: str) -> str:
    val = (raw or "").strip()
    if not val:
        return ""
    return _core_encrypt_secret(val)


def decrypt_secret(stored: Any) -> str:
    raw = str(stored or "").strip()
    if not raw:
        return ""
    try:
        return _core_decrypt_secret(raw).strip()
    except (InvalidToken, ValueError, Exception):
        return ""


def mask_secret(secret: Optional[str]) -> Optional[str]:
    raw = (secret or "").strip()
    if not raw:
        return None
    if len(raw) <= 12:
        return "*" * len(raw)
    return f"{raw[:9]}...{raw[-4:]}"


def _sanitize_single_line(raw: Optional[str], field_label: str, *, max_len: int = 512) -> str:
    val = (raw or "").strip()
    if not val:
        return ""
    if any(ord(ch) < 32 or ord(ch) == 127 for ch in val):
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail=f"{field_label} chứa ký tự điều khiển không hợp lệ (không được chứa xuống dòng).",
        )
    if len(val) > max_len:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail=f"{field_label} vượt quá độ dài tối đa ({max_len} ký tự).",
        )
    return val


def normalize_gdrive_remote_folder(raw: Optional[str]) -> str:
    default_folder = (
        getattr(get_settings(), "BACKUP_GDRIVE_DEFAULT_FOLDER", DEFAULT_GDRIVE_REMOTE_FOLDER)
        or DEFAULT_GDRIVE_REMOTE_FOLDER
    )
    val = (raw or "").strip()
    if not val:
        return default_folder
    if not val.startswith("/"):
        val = "/" + val
    val = re.sub(r"/+", "/", val).rstrip("/") or "/"
    if ".." in val.split("/") or not _GDRIVE_PATH_SAFE_RE.match(val):
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail="Thư mục đích trên Google Drive không hợp lệ (chỉ dùng chữ, số, dấu gạch ngang/dưới và dấu /, cấm '..').",
        )
    return val


def normalize_gdrive_root_folder_id(raw: Optional[str]) -> str:
    val = (raw or "").strip()
    if not val:
        return ""
    if not _GDRIVE_FOLDER_ID_RE.match(val):
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail="Root Folder ID không hợp lệ (chỉ gồm chữ cái, chữ số, '-' và '_', từ 8–128 ký tự).",
        )
    return val


def parse_gdrive_token_input(raw_token: Optional[str]) -> Tuple[str, Dict[str, Any]]:
    """Smart parser accepting plain Refresh Token (1//...) OR rclone/OAuth JSON token."""
    raw = (raw_token or "").strip()
    if not raw:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail="Vui lòng dán Google Drive Token (Refresh Token 1//... hoặc JSON từ rclone authorize).",
        )
    if len(raw) > 8192:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail="Google Drive Token vượt quá kích thước cho phép (8 KB).",
        )

    parsed: Optional[Dict[str, Any]] = None
    if "{" in raw and "}" in raw:
        start = raw.find("{")
        end = raw.rfind("}")
        candidate = raw[start : end + 1]
        try:
            obj = json.loads(candidate)
            if isinstance(obj, dict):
                parsed = obj
        except ValueError as exc:
            raise HTTPException(
                status_code=status.HTTP_400_BAD_REQUEST,
                detail="Định dạng JSON Token Google Drive không hợp lệ. Vui lòng copy nguyên khối {...} từ rclone authorize hoặc chỉ dán Refresh Token (1//...).",
            ) from exc

    if parsed is not None:
        refresh_token = str(parsed.get("refresh_token") or "").strip()
        access_token = str(parsed.get("access_token") or "").strip()
        token_type = str(parsed.get("token_type") or "Bearer").strip() or "Bearer"
        expiry = str(parsed.get("expiry") or "2000-01-01T00:00:00Z").strip()
        if not refresh_token:
            raise HTTPException(
                status_code=status.HTTP_400_BAD_REQUEST,
                detail="Token JSON thiếu trường 'refresh_token'. Hệ thống cần Refresh Token để backup tự động chạy lâu dài không bị hết hạn sau 1 giờ.",
            )
        if any(ord(ch) < 32 or ord(ch) == 127 for ch in refresh_token):
            raise HTTPException(
                status_code=status.HTTP_400_BAD_REQUEST,
                detail="Refresh token chứa ký tự điều khiển không hợp lệ.",
            )
        normalized = {
            "access_token": access_token,
            "token_type": token_type,
            "refresh_token": refresh_token,
            "expiry": expiry,
        }
        return json.dumps(normalized, separators=(",", ":")), normalized

    # Plain refresh token string (e.g. from Google OAuth 2.0 Playground: 1//04...)
    if any(ch.isspace() or ord(ch) < 32 or ord(ch) == 127 for ch in raw):
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail="Token không hợp lệ (không phải JSON hợp lệ và chứa khoảng trắng/xuống dòng). Vui lòng dán Refresh Token bắt đầu bằng '1//' hoặc JSON từ rclone.",
        )
    if raw.startswith("ya29."):
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail="Bạn đang dán Access Token ngắn hạn (ya29..., hết hạn sau 1 giờ). Vui lòng copy 'Refresh token' (bắt đầu bằng '1//') để backup chạy tự động lâu dài.",
        )
    if len(raw) < 20:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail="Refresh Token quá ngắn. Vui lòng copy đầy đủ Refresh Token (thường bắt đầu bằng '1//').",
        )

    normalized = {
        "access_token": "",
        "token_type": "Bearer",
        "refresh_token": raw,
        "expiry": "2000-01-01T00:00:00Z",
    }
    return json.dumps(normalized, separators=(",", ":")), normalized


def _extract_stored_token(raw_stored: Any) -> Tuple[str, Optional[Dict[str, Any]]]:
    decrypted = decrypt_secret(raw_stored)
    if not decrypted:
        return "", None
    try:
        obj = json.loads(decrypted)
        if isinstance(obj, dict):
            return decrypted, obj
    except ValueError:
        pass
    return decrypted, None


def _parse_iso(raw: Optional[str]) -> Optional[datetime]:
    if not raw:
        return None
    try:
        dt = datetime.fromisoformat(str(raw).strip().replace("Z", "+00:00"))
        return dt if dt.tzinfo is not None else dt.replace(tzinfo=timezone.utc)
    except ValueError:
        return None


def _read_json(path: Path) -> Optional[Dict[str, Any]]:
    if not path.is_file():
        return None
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
        return data if isinstance(data, dict) else None
    except Exception:
        return None


def _write_json_atomic(path: Path, payload: Dict[str, Any]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    fd, tmp_path = tempfile.mkstemp(prefix=".tmp_", suffix=".json", dir=str(path.parent))
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as fh:
            json.dump(payload, fh, ensure_ascii=False, indent=2)
        os.replace(tmp_path, path)
    finally:
        if os.path.exists(tmp_path):
            try:
                os.unlink(tmp_path)
            except OSError:
                pass


def _append_log(log_name: str, message: str) -> None:
    try:
        ts = datetime.now(VN_TZ).strftime("%Y-%m-%d %H:%M:%S+07:00")
        log_path = _logs_dir() / log_name
        with open(log_path, "a", encoding="utf-8") as fh:
            fh.write(f"[{ts}] {message}\n")
    except OSError:
        pass


def _read_log_tail(log_name: str, max_lines: int = 120) -> str:
    log_path = _logs_dir() / log_name
    if not log_path.is_file():
        return ""
    try:
        lines = log_path.read_text(encoding="utf-8", errors="replace").splitlines()
        return "\n".join(lines[-max_lines:])
    except OSError:
        return ""


def _scan_local_backup_files() -> List[Dict[str, Any]]:
    base = _local_dumps_dir()
    files: List[Dict[str, Any]] = []
    for kind in ("hourly", "daily", "manual"):
        sub = base / kind
        if not sub.is_dir():
            continue
        for f in sub.glob("*.dump"):
            try:
                st = f.stat()
                sha_file = f.with_suffix(f.suffix + ".sha256")
                files.append(
                    {
                        "name": f.name,
                        "type": kind,
                        "relative_path": f"{kind}/{f.name}",
                        "size_bytes": st.st_size,
                        "created_at": datetime.fromtimestamp(st.st_mtime, tz=VN_TZ).isoformat(),
                        "has_checksum": sha_file.is_file(),
                    }
                )
            except OSError:
                continue
    files.sort(key=lambda x: x["created_at"], reverse=True)
    return files


def _latest_verified_local_dump() -> Optional[Tuple[Path, str]]:
    base = _local_dumps_dir()
    candidates: List[Tuple[float, Path, str]] = []
    for kind in ("daily", "hourly", "manual"):
        sub = base / kind
        if not sub.is_dir():
            continue
        for f in sub.glob("*.dump"):
            try:
                st = f.stat()
                if st.st_size > 0:
                    candidates.append((st.st_mtime, f, kind))
            except OSError:
                continue
    if not candidates:
        return None
    candidates.sort(key=lambda x: x[0], reverse=True)
    _, path, kind = candidates[0]
    return path, kind


def _compute_file_md5(path: Path) -> str:
    md5_hash = hashlib.md5()
    with open(path, "rb") as fh:
        for chunk in iter(lambda: fh.read(1024 * 1024), b""):
            md5_hash.update(chunk)
    return md5_hash.hexdigest()


def _read_file_chunk(path: Path, offset: int, size: int) -> bytes:
    with open(path, "rb") as fh:
        fh.seek(offset)
        return fh.read(size)


class BackupMonitorService:
    """Async service managing 2-Tier Local PostgreSQL + Offsite Google Drive Backup for UMP."""

    @staticmethod
    def _create_http_client(timeout: float = 20.0) -> httpx.AsyncClient:
        return httpx.AsyncClient(timeout=timeout)

    @staticmethod
    async def _load_gdrive_config_row(db: AsyncSession) -> Optional[BackupConfig]:
        stmt = select(BackupConfig).where(BackupConfig.config_key == BACKUP_GDRIVE_CONFIG_KEY)
        res = await db.execute(stmt)
        return res.scalar_one_or_none()

    @classmethod
    async def _exchange_refresh_token(
        cls,
        client: httpx.AsyncClient,
        client_id: str,
        client_secret: str,
        refresh_token: str,
    ) -> str:
        try:
            resp = await client.post(
                "https://oauth2.googleapis.com/token",
                data={
                    "client_id": client_id,
                    "client_secret": client_secret,
                    "refresh_token": refresh_token,
                    "grant_type": "refresh_token",
                },
                timeout=15.0,
            )
        except httpx.HTTPError as exc:
            raise RuntimeError(
                f"Lỗi kết nối tới Google OAuth (oauth2.googleapis.com): {type(exc).__name__}"
            ) from exc

        if resp.status_code != 200:
            err_code = ""
            err_desc = f"HTTP {resp.status_code}"
            try:
                ej = resp.json()
                if isinstance(ej, dict):
                    err_code = str(ej.get("error") or "")
                    err_desc = str(ej.get("error_description") or err_code or err_desc)[:200]
            except Exception:
                pass
            hint = ""
            if err_code == "invalid_grant":
                hint = (
                    " (Refresh Token đã hết hạn hoặc bị thu hồi — hãy lấy lại Token mới "
                    "và kiểm tra OAuth app đã Publish Production chưa)."
                )
            elif err_code in ("invalid_client", "unauthorized_client"):
                hint = " (Client ID hoặc Client Secret không khớp với ứng dụng tạo ra Token này)."
            raise ValueError(f"Xác thực Google OAuth thất bại: {err_desc}{hint}")

        data = resp.json()
        access_token = str(data.get("access_token") or "").strip()
        if not access_token:
            raise ValueError("Google OAuth không trả về access_token hợp lệ.")
        return access_token

    @classmethod
    async def _drive_ensure_folder_path(
        cls,
        client: httpx.AsyncClient,
        access_token: str,
        remote_folder: str,
        root_folder_id: str = "",
    ) -> str:
        headers = {"Authorization": f"Bearer {access_token}"}
        parent_id = root_folder_id.strip() or "root"
        segments = [seg for seg in remote_folder.strip("/").split("/") if seg]
        for seg in segments:
            safe_seg = seg.replace("\\", "\\\\").replace("'", "\\'")
            q = (
                f"mimeType='application/vnd.google-apps.folder' "
                f"and name='{safe_seg}' and '{parent_id}' in parents and trashed=false"
            )
            r = await client.get(
                "https://www.googleapis.com/drive/v3/files",
                params={"q": q, "fields": "files(id,name)", "pageSize": 5},
                headers=headers,
                timeout=15.0,
            )
            if r.status_code != 200:
                raise RuntimeError(
                    f"Không tìm được thư mục '{seg}' trên Google Drive (HTTP {r.status_code})."
                )
            found = (r.json() or {}).get("files") or []
            if found:
                parent_id = found[0]["id"]
                continue

            create_r = await client.post(
                "https://www.googleapis.com/drive/v3/files",
                params={"fields": "id,name"},
                headers={**headers, "Content-Type": "application/json"},
                json={
                    "name": seg,
                    "mimeType": "application/vnd.google-apps.folder",
                    "parents": [parent_id],
                },
                timeout=15.0,
            )
            if create_r.status_code not in (200, 201):
                raise RuntimeError(
                    f"Không tạo được thư mục '{seg}' trên Google Drive (HTTP {create_r.status_code})."
                )
            parent_id = create_r.json()["id"]
        return parent_id

    @classmethod
    async def _drive_upload_file_resumable(
        cls,
        client: httpx.AsyncClient,
        access_token: str,
        local_path: Path,
        parent_folder_id: str,
        mime_type: str = "application/octet-stream",
    ) -> Dict[str, Any]:
        file_size = local_path.stat().st_size
        local_md5 = await asyncio.to_thread(_compute_file_md5, local_path)

        init_resp = await client.post(
            "https://www.googleapis.com/upload/drive/v3/files",
            params={"uploadType": "resumable", "fields": "id,name,size,md5Checksum,createdTime"},
            headers={
                "Authorization": f"Bearer {access_token}",
                "Content-Type": "application/json; charset=UTF-8",
                "X-Upload-Content-Type": mime_type,
                "X-Upload-Content-Length": str(file_size),
            },
            json={"name": local_path.name, "parents": [parent_folder_id]},
            timeout=20.0,
        )
        if init_resp.status_code not in (200, 201):
            raise RuntimeError(
                f"Khởi tạo Resumable Upload thất bại (HTTP {init_resp.status_code}): {init_resp.text[:200]}"
            )

        upload_url = init_resp.headers.get("Location") or init_resp.headers.get("location")
        if not upload_url:
            raise RuntimeError("Google Drive API không trả về Location header cho Resumable Upload.")

        chunk_size = 8 * 1024 * 1024  # 8 MB chunks (multiple of 256 KB)
        uploaded_meta: Optional[Dict[str, Any]] = None
        offset = 0
        while offset < file_size:
            data = await asyncio.to_thread(_read_file_chunk, local_path, offset, chunk_size)
            if not data:
                break
            end = offset + len(data) - 1
            put_resp = await client.put(
                upload_url,
                headers={
                    "Content-Length": str(len(data)),
                    "Content-Range": f"bytes {offset}-{end}/{file_size}",
                    "Content-Type": mime_type,
                },
                content=data,
                timeout=120.0,
            )
            if put_resp.status_code in (200, 201):
                uploaded_meta = put_resp.json()
                break
            if put_resp.status_code != 308:
                raise RuntimeError(
                    f"Upload chunk thất bại (HTTP {put_resp.status_code}): {put_resp.text[:200]}"
                )
            offset += len(data)

        if not uploaded_meta:
            raise RuntimeError("Upload kết thúc nhưng không nhận được metadata phản hồi từ Google Drive.")

        remote_size = int(uploaded_meta.get("size") or 0)
        remote_md5 = str(uploaded_meta.get("md5Checksum") or "").lower()
        if remote_size != file_size or (remote_md5 and remote_md5 != local_md5):
            raise RuntimeError(
                f"Xác minh toàn vẹn sau upload thất bại (size {remote_size}/{file_size}, md5 {remote_md5}/{local_md5})."
            )
        return uploaded_meta

    @classmethod
    async def _drive_apply_retention(
        cls,
        client: httpx.AsyncClient,
        access_token: str,
        folder_id: str,
        keep_days: int,
    ) -> int:
        cutoff = (datetime.now(timezone.utc) - timedelta(days=keep_days)).strftime("%Y-%m-%dT%H:%M:%SZ")
        headers = {"Authorization": f"Bearer {access_token}"}
        q = f"'{folder_id}' in parents and trashed=false and createdTime < '{cutoff}'"
        r = await client.get(
            "https://www.googleapis.com/drive/v3/files",
            params={"q": q, "fields": "files(id,name,createdTime)", "pageSize": 100},
            headers=headers,
            timeout=15.0,
        )
        if r.status_code != 200:
            return 0
        deleted = 0
        for item in (r.json() or {}).get("files") or []:
            dr = await client.delete(
                f"https://www.googleapis.com/drive/v3/files/{item['id']}",
                headers=headers,
                timeout=15.0,
            )
            if dr.status_code in (200, 204):
                deleted += 1
        return deleted

    @classmethod
    async def get_gdrive_backup_settings(cls, db: AsyncSession) -> Dict[str, Any]:
        row = await cls._load_gdrive_config_row(db)
        val = dict(row.value_json or {}) if row and isinstance(row.value_json, dict) else {}

        client_id = str(val.get("client_id") or "").strip()
        client_secret = decrypt_secret(val.get("client_secret"))
        token_raw, token_obj = _extract_stored_token(val.get("token_json"))
        refresh_token = str((token_obj or {}).get("refresh_token") or "").strip()
        default_folder = getattr(get_settings(), "BACKUP_GDRIVE_DEFAULT_FOLDER", DEFAULT_GDRIVE_REMOTE_FOLDER)
        remote_folder = str(val.get("remote_folder") or default_folder).strip() or default_folder
        root_folder_id = str(val.get("root_folder_id") or "").strip()

        gd_state = _read_json(_state_dir() / "gdrive_status.json") or {}

        return {
            "enabled": bool(val.get("enabled", False)),
            "client_id": client_id,
            "has_client_secret": bool(client_secret),
            "client_secret_masked": mask_secret(client_secret),
            "has_token": bool(token_raw and refresh_token),
            "token_masked": mask_secret(refresh_token) if refresh_token else None,
            "remote_folder": remote_folder,
            "root_folder_id": root_folder_id,
            "remote_target": f"gdrive:{remote_folder}" if val.get("enabled") else None,
            "account_email": val.get("account_email"),
            "account_name": val.get("account_name"),
            "quota_used_gb": val.get("quota_used_gb"),
            "quota_limit_gb": val.get("quota_limit_gb"),
            "quota_free_gb": val.get("quota_free_gb"),
            "updated_at": row.updated_at.isoformat() if row and row.updated_at else val.get("updated_at"),
            "last_test_at": val.get("last_test_at"),
            "last_test_ok": val.get("last_test_ok"),
            "last_test_message": val.get("last_test_message"),
            "host_sync_pending": False,
            "host_synced_at": gd_state.get("last_success_at") or val.get("updated_at"),
            "host_remote_target": f"gdrive:{remote_folder}",
        }

    @classmethod
    async def update_gdrive_backup_settings(
        cls,
        db: AsyncSession,
        current_user: Any,
        *,
        enabled: bool,
        client_id: Optional[str] = None,
        client_secret: Optional[str] = None,
        clear_client_secret: bool = False,
        token: Optional[str] = None,
        clear_token: bool = False,
        remote_folder: Optional[str] = None,
        root_folder_id: Optional[str] = None,
        client_ip: Optional[str] = None,
        user_agent: Optional[str] = None,
    ) -> Dict[str, Any]:
        row = await cls._load_gdrive_config_row(db)
        existing = dict(row.value_json or {}) if row and isinstance(row.value_json, dict) else {}

        if client_id is not None:
            final_client_id = _sanitize_single_line(client_id, "OAuth Client ID", max_len=256)
        else:
            final_client_id = str(existing.get("client_id") or "").strip()

        if clear_client_secret:
            final_client_secret = ""
        elif client_secret is not None and client_secret.strip():
            final_client_secret = _sanitize_single_line(client_secret, "OAuth Client Secret", max_len=256)
        else:
            final_client_secret = decrypt_secret(existing.get("client_secret"))

        if clear_token:
            final_token_json = ""
            final_refresh_token = ""
        elif token is not None and token.strip():
            final_token_json, parsed_tok = parse_gdrive_token_input(token)
            final_refresh_token = str(parsed_tok.get("refresh_token") or "")
        else:
            existing_tok_raw, existing_tok_obj = _extract_stored_token(existing.get("token_json"))
            final_token_json = existing_tok_raw
            final_refresh_token = str((existing_tok_obj or {}).get("refresh_token") or "")

        final_remote_folder = (
            normalize_gdrive_remote_folder(remote_folder)
            if remote_folder is not None
            else normalize_gdrive_remote_folder(existing.get("remote_folder"))
        )
        final_root_folder_id = (
            normalize_gdrive_root_folder_id(root_folder_id)
            if root_folder_id is not None
            else normalize_gdrive_root_folder_id(existing.get("root_folder_id"))
        )

        if bool(final_client_id) ^ bool(final_client_secret):
            raise HTTPException(
                status_code=status.HTTP_400_BAD_REQUEST,
                detail="Vui lòng nhập đầy đủ cả OAuth Client ID và OAuth Client Secret.",
            )

        if enabled and not final_refresh_token:
            raise HTTPException(
                status_code=status.HTTP_400_BAD_REQUEST,
                detail="Vui lòng dán Google Drive Token trước khi bật sao lưu Google Drive Tầng 2.",
            )

        if enabled and (not final_client_id or not final_client_secret):
            raise HTTPException(
                status_code=status.HTTP_400_BAD_REQUEST,
                detail="Vui lòng nhập đầy đủ OAuth Client ID và OAuth Client Secret để hệ thống tự động làm mới Access Token khi backup lên Google Drive.",
            )

        now = datetime.now(timezone.utc)
        now_iso = now.isoformat()
        actor_name = getattr(current_user, "username", None) or "admin"
        actor_id = getattr(current_user, "id", None)

        stored_secret = encrypt_secret(final_client_secret) if final_client_secret else ""
        stored_token = encrypt_secret(final_token_json) if final_token_json else ""

        creds_changed = (
            final_client_id != str(existing.get("client_id") or "").strip()
            or bool(token and token.strip())
            or clear_token
            or bool(client_secret and client_secret.strip())
            or clear_client_secret
        )

        new_val = {
            "enabled": bool(enabled),
            "client_id": final_client_id,
            "client_secret": stored_secret,
            "token_json": stored_token,
            "remote_folder": final_remote_folder,
            "root_folder_id": final_root_folder_id,
            "account_email": None if creds_changed else existing.get("account_email"),
            "account_name": None if creds_changed else existing.get("account_name"),
            "quota_used_gb": None if creds_changed else existing.get("quota_used_gb"),
            "quota_limit_gb": None if creds_changed else existing.get("quota_limit_gb"),
            "quota_free_gb": None if creds_changed else existing.get("quota_free_gb"),
            "updated_at": now_iso,
            "last_test_at": None if creds_changed else existing.get("last_test_at"),
            "last_test_ok": None if creds_changed else existing.get("last_test_ok"),
            "last_test_message": None if creds_changed else existing.get("last_test_message"),
        }

        if row is None:
            row = BackupConfig(
                config_key=BACKUP_GDRIVE_CONFIG_KEY,
                value_json=new_val,
                updated_by=actor_name,
            )
            db.add(row)
        else:
            row.value_json = new_val
            row.updated_by = actor_name

        # Strictly masked audit trail (NO plaintext secrets)
        db.add(
            AuditSecurityLog(
                user_id=actor_id,
                username=actor_name,
                event_type="BACKUP_GDRIVE_CONFIG_UPDATE",
                ip_address=client_ip,
                user_agent=(user_agent or "")[:255] if user_agent else None,
                details=json.dumps(
                    {
                        "old": {
                            "enabled": bool(existing.get("enabled", False)),
                            "has_client_id": bool(existing.get("client_id")),
                            "has_client_secret": bool(existing.get("client_secret")),
                            "has_token": bool(existing.get("token_json")),
                            "remote_folder": existing.get("remote_folder"),
                        },
                        "new": {
                            "enabled": bool(enabled),
                            "has_client_id": bool(final_client_id),
                            "has_client_secret": bool(final_client_secret),
                            "has_token": bool(final_refresh_token),
                            "token_masked": mask_secret(final_refresh_token),
                            "remote_folder": final_remote_folder,
                            "root_folder_id": final_root_folder_id,
                        },
                    },
                    ensure_ascii=False,
                ),
            )
        )
        await db.commit()
        await db.refresh(row)
        return await cls.get_gdrive_backup_settings(db)

    @classmethod
    async def test_gdrive_backup_settings(
        cls,
        db: AsyncSession,
        *,
        client_id: Optional[str] = None,
        client_secret: Optional[str] = None,
        token: Optional[str] = None,
    ) -> Dict[str, Any]:
        row = await cls._load_gdrive_config_row(db)
        existing = dict(row.value_json or {}) if row and isinstance(row.value_json, dict) else {}

        eff_client_id = (
            _sanitize_single_line(client_id, "OAuth Client ID", max_len=256)
            if client_id and client_id.strip()
            else str(existing.get("client_id") or "").strip()
        )
        eff_client_secret = (
            _sanitize_single_line(client_secret, "OAuth Client Secret", max_len=256)
            if client_secret and client_secret.strip()
            else decrypt_secret(existing.get("client_secret"))
        )

        if token and token.strip():
            _, tok_obj = parse_gdrive_token_input(token)
        else:
            _, tok_obj = _extract_stored_token(existing.get("token_json"))

        if not tok_obj or not str(tok_obj.get("refresh_token") or "").strip():
            raise HTTPException(
                status_code=status.HTTP_400_BAD_REQUEST,
                detail="Chưa có Google Drive Token để kiểm tra. Vui lòng dán Token trước.",
            )

        refresh_token = str(tok_obj.get("refresh_token") or "").strip()
        access_token = str(tok_obj.get("access_token") or "").strip()
        now = datetime.now(timezone.utc)

        async with cls._create_http_client(timeout=20.0) as client:
            if eff_client_id and eff_client_secret:
                try:
                    access_token = await cls._exchange_refresh_token(
                        client, eff_client_id, eff_client_secret, refresh_token
                    )
                except ValueError as exc:
                    return {
                        "ok": False,
                        "message": str(exc),
                        "account_email": None,
                        "account_name": None,
                        "quota_used_gb": None,
                        "quota_limit_gb": None,
                        "quota_free_gb": None,
                        "quota_warning": False,
                        "tested_at": now.isoformat(),
                    }
                except RuntimeError as exc:
                    raise HTTPException(status_code=status.HTTP_502_BAD_GATEWAY, detail=str(exc)) from exc
            elif not access_token:
                return {
                    "ok": False,
                    "message": "Vui lòng nhập kèm OAuth Client ID và Client Secret để kiểm tra & tự làm mới Refresh Token trực tuyến.",
                    "account_email": None,
                    "account_name": None,
                    "quota_used_gb": None,
                    "quota_limit_gb": None,
                    "quota_free_gb": None,
                    "quota_warning": False,
                    "tested_at": now.isoformat(),
                }

            try:
                about_resp = await client.get(
                    "https://www.googleapis.com/drive/v3/about",
                    params={"fields": "user(emailAddress,displayName),storageQuota(limit,usage,usageInDrive)"},
                    headers={"Authorization": f"Bearer {access_token}"},
                    timeout=15.0,
                )
            except httpx.HTTPError as exc:
                raise HTTPException(
                    status_code=status.HTTP_502_BAD_GATEWAY,
                    detail=f"Không thể kết nối tới Google Drive API: {type(exc).__name__}",
                ) from exc

        if about_resp.status_code != 200:
            err_msg = f"HTTP {about_resp.status_code}"
            try:
                ej = about_resp.json()
                if isinstance(ej, dict) and isinstance(ej.get("error"), dict):
                    err_msg = str(ej["error"].get("message") or err_msg)[:200]
            except Exception:
                pass
            return {
                "ok": False,
                "message": (
                    f"Token hợp lệ nhưng không gọi được Google Drive API ({err_msg}). "
                    "Kiểm tra đã bật 'Google Drive API' và chọn scope '.../auth/drive' chưa."
                ),
                "account_email": None,
                "account_name": None,
                "quota_used_gb": None,
                "quota_limit_gb": None,
                "quota_free_gb": None,
                "quota_warning": False,
                "tested_at": now.isoformat(),
            }

        about = about_resp.json()
        user_info = about.get("user") if isinstance(about.get("user"), dict) else {}
        quota_info = about.get("storageQuota") if isinstance(about.get("storageQuota"), dict) else {}

        email = str(user_info.get("emailAddress") or "").strip() or None
        display_name = str(user_info.get("displayName") or "").strip() or None

        usage_bytes = int(quota_info.get("usage") or 0)
        limit_raw = quota_info.get("limit")
        limit_bytes = int(limit_raw) if limit_raw not in (None, "", "0") else None

        used_gb = round(usage_bytes / (1024**3), 2)
        limit_gb = round(limit_bytes / (1024**3), 2) if limit_bytes is not None else None
        free_gb = round(max(0, limit_bytes - usage_bytes) / (1024**3), 2) if limit_bytes is not None else None
        quota_warning = bool(free_gb is not None and free_gb < 2.0)

        if limit_gb is not None and free_gb is not None:
            if free_gb < 0.5:
                ok_flag = False
                msg = (
                    f"Kết nối thành công tới {email or 'Google Drive'}, NHƯNG dung lượng gần đầy "
                    f"({used_gb}/{limit_gb} GB, chỉ còn {free_gb} GB trống) — không đủ để backup!"
                )
            elif quota_warning:
                ok_flag = True
                msg = (
                    f"Kết nối thành công tới {email or 'Google Drive'} "
                    f"(đã dùng {used_gb}/{limit_gb} GB, còn trống {free_gb} GB — nên dọn thêm dung lượng)."
                )
            else:
                ok_flag = True
                msg = f"Kết nối thành công tới {email or 'Google Drive'} — còn trống {free_gb} GB / {limit_gb} GB."
        else:
            ok_flag = True
            msg = f"Kết nối thành công tới {email or 'Google Drive'} (đã dùng {used_gb} GB, không giới hạn quota)."

        if row is not None:
            updated_val = dict(existing)
            updated_val["account_email"] = email
            updated_val["account_name"] = display_name
            updated_val["quota_used_gb"] = used_gb
            updated_val["quota_limit_gb"] = limit_gb
            updated_val["quota_free_gb"] = free_gb
            updated_val["last_test_at"] = now.isoformat()
            updated_val["last_test_ok"] = ok_flag
            updated_val["last_test_message"] = msg
            row.value_json = updated_val
            await db.commit()

        return {
            "ok": ok_flag,
            "message": msg,
            "account_email": email,
            "account_name": display_name,
            "quota_used_gb": used_gb,
            "quota_limit_gb": limit_gb,
            "quota_free_gb": free_gb,
            "quota_warning": quota_warning,
            "tested_at": now.isoformat(),
        }

    @classmethod
    async def run_gdrive_offsite_backup(
        cls,
        db: AsyncSession,
        *,
        kind: str = "manual",
        actor: str = "scheduler",
    ) -> Dict[str, Any]:
        """Upload latest verified local PostgreSQL dump + sha256 directly to Google Drive v3."""
        if _GDRIVE_UPLOAD_LOCK.locked():
            return {"ok": False, "message": "Tiến trình backup Google Drive đang chạy, bỏ qua lượt chồng."}

        async with _GDRIVE_UPLOAD_LOCK:
            started_at = datetime.now(VN_TZ).isoformat()
            state_path = _state_dir() / "gdrive_status.json"
            prev_state = _read_json(state_path) or {}
            _write_json_atomic(
                state_path,
                {
                    **prev_state,
                    "running": True,
                    "last_run_at": started_at,
                    "last_run_kind": kind,
                    "last_actor": actor,
                },
            )
            try:
                row = await cls._load_gdrive_config_row(db)
                val = dict(row.value_json or {}) if row and isinstance(row.value_json, dict) else {}
                if not val.get("enabled"):
                    msg = "Sao lưu Google Drive Tầng 2 đang tắt."
                    _append_log("gdrive_backup.log", f"[SKIP] {msg}")
                    _write_json_atomic(
                        state_path,
                        {
                            **prev_state,
                            "running": False,
                            "last_run_at": started_at,
                            "last_status": "disabled",
                            "last_error": None,
                        },
                    )
                    return {"ok": False, "message": msg}

                client_id = str(val.get("client_id") or "").strip()
                client_secret = decrypt_secret(val.get("client_secret"))
                _, tok_obj = _extract_stored_token(val.get("token_json"))
                refresh_token = str((tok_obj or {}).get("refresh_token") or "").strip()
                remote_folder = normalize_gdrive_remote_folder(val.get("remote_folder"))
                root_folder_id = normalize_gdrive_root_folder_id(val.get("root_folder_id"))

                if not (client_id and client_secret and refresh_token):
                    raise ValueError(
                        "Thiếu OAuth Client ID, Client Secret hoặc Refresh Token trong cấu hình Google Drive."
                    )

                latest = _latest_verified_local_dump()
                if not latest:
                    raise RuntimeError(
                        "Chưa có file backup Local (.dump) nào để tải lên Google Drive. Hãy chạy Backup Local trước."
                    )
                dump_path, src_kind = latest
                sub_folder = kind if kind in ("daily", "intraday", "manual") else src_kind
                target_folder = f"{remote_folder.rstrip('/')}/{sub_folder}"

                _append_log(
                    "gdrive_backup.log",
                    f"[START] Bắt đầu upload '{dump_path.name}' ({dump_path.stat().st_size} bytes) -> gdrive:{target_folder} (by {actor})",
                )
                async with cls._create_http_client(timeout=120.0) as client:
                    access_token = await cls._exchange_refresh_token(
                        client, client_id, client_secret, refresh_token
                    )
                    folder_id = await cls._drive_ensure_folder_path(
                        client, access_token, target_folder, root_folder_id=root_folder_id
                    )
                    dump_meta = await cls._drive_upload_file_resumable(
                        client, access_token, dump_path, folder_id
                    )
                    sha_path = dump_path.with_suffix(dump_path.suffix + ".sha256")
                    if sha_path.is_file():
                        await cls._drive_upload_file_resumable(
                            client, access_token, sha_path, folder_id, mime_type="text/plain"
                        )

                    keep_days = 30 if sub_folder == "daily" else (7 if sub_folder == "intraday" else 14)
                    pruned = await cls._drive_apply_retention(
                        client, access_token, folder_id, keep_days=keep_days
                    )

                finished_at = datetime.now(VN_TZ).isoformat()
                _append_log(
                    "gdrive_backup.log",
                    f"[SUCCESS] Upload & xác minh MD5 thành công '{dump_path.name}' "
                    f"(file_id={dump_meta.get('id')}, size={dump_meta.get('size')} bytes, pruned_old={pruned}).",
                )
                new_state = {
                    "running": False,
                    "last_run_at": finished_at,
                    "last_success_at": finished_at,
                    "last_daily_success_date": (
                        datetime.now(VN_TZ).date().isoformat()
                        if sub_folder == "daily"
                        else prev_state.get("last_daily_success_date")
                    ),
                    "last_status": "healthy",
                    "last_error": None,
                    "last_file_name": dump_path.name,
                    "last_file_size_bytes": int(dump_meta.get("size") or dump_path.stat().st_size),
                    "last_drive_file_id": dump_meta.get("id"),
                    "remote_folder": remote_folder,
                    "target_folder": target_folder,
                    "total_uploaded_count": int(prev_state.get("total_uploaded_count") or 0) + 1,
                    "last_actor": actor,
                }
                _write_json_atomic(state_path, new_state)
                return {
                    "ok": True,
                    "message": f"Đã upload thành công '{dump_path.name}' lên Google Drive.",
                    "state": new_state,
                }
            except Exception as exc:
                err_text = str(exc)[:400]
                finished_at = datetime.now(VN_TZ).isoformat()
                _append_log("gdrive_backup.log", f"[ERROR] Backup Google Drive thất bại: {err_text}")
                _write_json_atomic(
                    state_path,
                    {
                        **prev_state,
                        "running": False,
                        "last_run_at": finished_at,
                        "last_status": "critical",
                        "last_error": err_text,
                        "last_actor": actor,
                    },
                )
                return {"ok": False, "message": err_text}

    @classmethod
    async def trigger_local_backup(
        cls,
        db: AsyncSession,
        current_user: Any,
        *,
        client_ip: Optional[str] = None,
        user_agent: Optional[str] = None,
    ) -> Dict[str, Any]:
        sdir = _state_dir()
        trigger_file = sdir / "trigger_request.json"
        lock_file = sdir / "local_backup.lock"
        last_trigger_file = sdir / "last_local_trigger.json"
        cooldown = int(getattr(get_settings(), "BACKUP_MANUAL_COOLDOWN_SECONDS", MANUAL_BACKUP_COOLDOWN_SECONDS))

        if lock_file.is_file() or trigger_file.is_file():
            raise HTTPException(
                status_code=status.HTTP_409_CONFLICT,
                detail="Đang có tiến trình Backup Local đang chạy hoặc đang chờ thực thi. Vui lòng đợi hoàn tất.",
            )

        now = datetime.now(timezone.utc)
        last_trig = _read_json(last_trigger_file)
        if last_trig and last_trig.get("requested_at"):
            prev_dt = _parse_iso(last_trig.get("requested_at"))
            if prev_dt:
                elapsed = (now - prev_dt).total_seconds()
                if elapsed < cooldown:
                    wait_s = int(cooldown - elapsed)
                    raise HTTPException(
                        status_code=status.HTTP_429_TOO_MANY_REQUESTS,
                        detail=f"Vừa yêu cầu Backup Local gần đây. Vui lòng đợi thêm {wait_s} giây trước khi chạy lại.",
                    )

        actor_name = getattr(current_user, "username", None) or "admin"
        actor_id = getattr(current_user, "id", None)
        req_payload = {
            "action": "local_backup",
            "requested_by": actor_name,
            "requested_at": now.isoformat(),
        }
        _write_json_atomic(trigger_file, req_payload)
        _write_json_atomic(last_trigger_file, req_payload)
        _append_log(
            "local_backup.log",
            f"[TRIGGER] Quản trị viên '{actor_name}' đã gửi yêu cầu chạy Backup Local thủ công.",
        )

        db.add(
            AuditSecurityLog(
                user_id=actor_id,
                username=actor_name,
                event_type="BACKUP_LOCAL_TRIGGER",
                ip_address=client_ip,
                user_agent=(user_agent or "")[:255] if user_agent else None,
                details=json.dumps(
                    {"action": "local_backup", "requested_at": now.isoformat()},
                    ensure_ascii=False,
                ),
            )
        )
        await db.commit()

        return {
            "accepted": True,
            "action": "local_backup",
            "message": "Đã gửi lệnh Backup Local vào hàng đợi. Máy chủ host sẽ thực thi pg_dump trong vòng 60 giây.",
            "requested_at": now.isoformat(),
            "cooldown_seconds": cooldown,
        }

    @classmethod
    async def trigger_gdrive_backup(
        cls,
        db: AsyncSession,
        current_user: Any,
        *,
        client_ip: Optional[str] = None,
        user_agent: Optional[str] = None,
        launch_background: bool = True,
    ) -> Dict[str, Any]:
        cfg = await cls.get_gdrive_backup_settings(db)
        if not cfg.get("enabled"):
            raise HTTPException(
                status_code=status.HTTP_400_BAD_REQUEST,
                detail="Sao lưu Google Drive Tầng 2 chưa được bật. Vui lòng bật và lưu cấu hình trước.",
            )
        if not cfg.get("has_token") or not cfg.get("client_id") or not cfg.get("has_client_secret"):
            raise HTTPException(
                status_code=status.HTTP_400_BAD_REQUEST,
                detail="Chưa có đủ OAuth Client ID, Client Secret và Google Drive Token để chạy backup.",
            )

        sdir = _state_dir()
        gd_state = _read_json(sdir / "gdrive_status.json") or {}
        if _GDRIVE_UPLOAD_LOCK.locked() or gd_state.get("running"):
            raise HTTPException(
                status_code=status.HTTP_409_CONFLICT,
                detail="Tiến trình Backup Google Drive đang chạy. Vui lòng đợi hoàn tất.",
            )

        now = datetime.now(timezone.utc)
        cooldown = int(getattr(get_settings(), "BACKUP_MANUAL_COOLDOWN_SECONDS", MANUAL_BACKUP_COOLDOWN_SECONDS))
        last_trig_file = sdir / "last_gdrive_trigger.json"
        last_trig = _read_json(last_trig_file)
        if last_trig and last_trig.get("requested_at"):
            prev_dt = _parse_iso(last_trig.get("requested_at"))
            if prev_dt:
                elapsed = (now - prev_dt).total_seconds()
                if elapsed < cooldown:
                    wait_s = int(cooldown - elapsed)
                    raise HTTPException(
                        status_code=status.HTTP_429_TOO_MANY_REQUESTS,
                        detail=f"Vừa chạy Backup Google Drive gần đây. Vui lòng đợi thêm {wait_s} giây.",
                    )

        if not _latest_verified_local_dump():
            raise HTTPException(
                status_code=status.HTTP_400_BAD_REQUEST,
                detail="Chưa có file backup Local (.dump) nào trên máy chủ. Hãy chạy 'Backup Local ngay' trước.",
            )

        actor_name = getattr(current_user, "username", None) or "admin"
        actor_id = getattr(current_user, "id", None)
        _write_json_atomic(
            last_trig_file,
            {"action": "gdrive_backup", "requested_by": actor_name, "requested_at": now.isoformat()},
        )

        db.add(
            AuditSecurityLog(
                user_id=actor_id,
                username=actor_name,
                event_type="BACKUP_GDRIVE_TRIGGER",
                ip_address=client_ip,
                user_agent=(user_agent or "")[:255] if user_agent else None,
                details=json.dumps(
                    {"action": "gdrive_backup", "remote_folder": cfg.get("remote_folder")},
                    ensure_ascii=False,
                ),
            )
        )
        await db.commit()

        if launch_background:
            async def _runner() -> None:
                try:
                    async with AsyncSessionLocal() as bg_db:
                        await cls.run_gdrive_offsite_backup(bg_db, kind="manual", actor=actor_name)
                except Exception as exc:
                    logger.warning(f"Manual Google Drive backup task failed: {exc}")

            task = asyncio.create_task(_runner())
            _MANUAL_BG_TASKS.add(task)
            task.add_done_callback(_MANUAL_BG_TASKS.discard)

        return {
            "accepted": True,
            "action": "gdrive_backup",
            "message": "Đã kích hoạt tải bản backup PostgreSQL mới nhất lên Google Drive. Kiểm tra log trực tiếp sau vài giây.",
            "requested_at": now.isoformat(),
            "cooldown_seconds": cooldown,
        }

    @classmethod
    async def get_backup_overview(cls, db: AsyncSession) -> Dict[str, Any]:
        now = datetime.now(timezone.utc)
        sdir = _state_dir()

        # 1. Live DB size from PostgreSQL (safe fallback on SQLite in tests)
        db_size_pretty = "N/A"
        db_size_bytes = 0
        pg_version = "PostgreSQL"
        try:
            row_sz = (
                await db.execute(
                    sa_text(
                        "SELECT pg_size_pretty(pg_database_size(current_database())), "
                        "pg_database_size(current_database()), version()"
                    )
                )
            ).first()
            if row_sz:
                db_size_pretty = str(row_sz[0] or "N/A")
                db_size_bytes = int(row_sz[1] or 0)
                pg_version = str(row_sz[2] or "PostgreSQL").split(",")[0]
        except Exception:
            pass

        # 2. Host telemetry snapshot (from Windows Scheduled Task)
        host_status = _read_json(sdir / "backup_status.json") or {}
        collected_at = host_status.get("collected_at")
        collected_dt = _parse_iso(collected_at)
        telemetry_stale = True
        if collected_dt:
            telemetry_stale = ((now - collected_dt).total_seconds() / 60.0) > TELEMETRY_STALE_MINUTES

        # 3. Local files scan
        recent_files = _scan_local_backup_files()
        latest_file = recent_files[0] if recent_files else None
        latest_age_min: Optional[float] = None
        if latest_file:
            lf_dt = _parse_iso(latest_file["created_at"])
            if lf_dt:
                latest_age_min = round((now - lf_dt).total_seconds() / 60.0, 1)

        local_status = "unknown"
        if latest_file:
            if latest_age_min is not None and latest_age_min <= 180:
                local_status = "healthy"
            elif latest_age_min is not None and latest_age_min <= 1440:
                local_status = "warning"
            else:
                local_status = "critical"
        elif host_status.get("local_last_error"):
            local_status = "critical"

        local_layer = {
            "status": local_status,
            "db_size_pretty": db_size_pretty,
            "db_size_bytes": db_size_bytes,
            "pg_version": pg_version,
            "total_files": len(recent_files),
            "hourly_count": sum(1 for f in recent_files if f["type"] == "hourly"),
            "daily_count": sum(1 for f in recent_files if f["type"] == "daily"),
            "manual_count": sum(1 for f in recent_files if f["type"] == "manual"),
            "latest_file": latest_file,
            "latest_age_minutes": latest_age_min,
            "last_run_at": host_status.get("local_last_run_at") or (latest_file["created_at"] if latest_file else None),
            "last_success_at": host_status.get("local_last_success_at") or (latest_file["created_at"] if latest_file else None),
            "last_error": host_status.get("local_last_error"),
            "running": (sdir / "local_backup.lock").is_file(),
            "trigger_pending": (sdir / "trigger_request.json").is_file(),
        }

        # 4. Tier 2 Google Drive layer
        gd_cfg = await cls.get_gdrive_backup_settings(db)
        gd_state = _read_json(sdir / "gdrive_status.json") or {}
        gd_last_success = gd_state.get("last_success_at")
        gd_last_dt = _parse_iso(gd_last_success)
        gd_age_hours = round((now - gd_last_dt).total_seconds() / 3600.0, 1) if gd_last_dt else None

        if not gd_cfg.get("enabled"):
            gd_status = "unknown"
        elif gd_state.get("last_status") == "critical" or (
            gd_cfg.get("quota_free_gb") is not None and gd_cfg["quota_free_gb"] < 0.5
        ):
            gd_status = "critical"
        elif gd_last_dt and gd_age_hours is not None and gd_age_hours <= 26:
            gd_status = (
                "warning"
                if (gd_cfg.get("quota_free_gb") is not None and gd_cfg["quota_free_gb"] < 2.0)
                else "healthy"
            )
        elif gd_cfg.get("has_token"):
            gd_status = "warning"
        else:
            gd_status = "unknown"

        gdrive_layer = {
            "status": gd_status,
            "enabled": bool(gd_cfg.get("enabled")),
            "configured": bool(
                gd_cfg.get("has_token") and gd_cfg.get("client_id") and gd_cfg.get("has_client_secret")
            ),
            "remote_folder": gd_cfg.get("remote_folder") or DEFAULT_GDRIVE_REMOTE_FOLDER,
            "account_email": gd_cfg.get("account_email"),
            "quota_used_gb": gd_cfg.get("quota_used_gb"),
            "quota_limit_gb": gd_cfg.get("quota_limit_gb"),
            "quota_free_gb": gd_cfg.get("quota_free_gb"),
            "last_run_at": gd_state.get("last_run_at"),
            "last_success_at": gd_last_success,
            "last_age_hours": gd_age_hours,
            "last_file_name": gd_state.get("last_file_name"),
            "last_file_size_bytes": gd_state.get("last_file_size_bytes"),
            "last_error": gd_state.get("last_error"),
            "total_uploaded_count": int(gd_state.get("total_uploaded_count") or 0),
            "running": _GDRIVE_UPLOAD_LOCK.locked() or bool(gd_state.get("running")),
        }

        # 5. Disk usage (prefer host snapshot; fallback container disk_usage)
        disk_info = host_status.get("disk")
        if not isinstance(disk_info, dict) or not disk_info.get("total_gb"):
            try:
                du = shutil.disk_usage(str(_backup_root_dir()))
                disk_info = {
                    "mount": str(_backup_root_dir()),
                    "total_gb": round(du.total / (1024**3), 1),
                    "used_gb": round(du.used / (1024**3), 1),
                    "free_gb": round(du.free / (1024**3), 1),
                    "percent_used": round((du.used / du.total) * 100, 1) if du.total else 0.0,
                }
            except OSError:
                disk_info = {"mount": "N/A", "total_gb": 0, "used_gb": 0, "free_gb": 0, "percent_used": 0}

        # 6. Overall status
        statuses = [local_layer["status"]]
        if gdrive_layer["enabled"]:
            statuses.append(gdrive_layer["status"])
        if "critical" in statuses or disk_info.get("percent_used", 0) >= 92:
            overall_status = "critical"
        elif "warning" in statuses or disk_info.get("percent_used", 0) >= 85:
            overall_status = "warning"
        elif all(s == "healthy" for s in statuses):
            overall_status = "healthy"
        else:
            overall_status = "unknown"

        return {
            "overall_status": overall_status,
            "collected_at": collected_at,
            "telemetry_stale": telemetry_stale,
            "host": host_status.get("host") or "naman-vps",
            "local": local_layer,
            "gdrive": gdrive_layer,
            "disk": disk_info,
            "recent_files": recent_files[:50],
            "logs": {
                "local": _read_log_tail("local_backup.log", 120),
                "gdrive": _read_log_tail("gdrive_backup.log", 120),
            },
        }

    @classmethod
    async def get_health_component(cls, db: AsyncSession, *, is_test_env: bool = False) -> ComponentHealth:
        """Build a concise ComponentHealth card for /api/v1/system/health."""
        name = "Backup & Disaster Recovery (Local + Google Drive)"
        if is_test_env:
            return ComponentHealth(
                name=name,
                status="UP",
                details="Backup Monitor sẵn sàng (Test mode)",
            )
        try:
            ov = await cls.get_backup_overview(db)
            overall = ov.get("overall_status", "unknown")
            local = ov.get("local") or {}
            gdrive = ov.get("gdrive") or {}
            disk = ov.get("disk") or {}

            latest = local.get("latest_file")
            age_min = local.get("latest_age_minutes")
            if latest:
                local_desc = (
                    f"Local: {local.get('total_files', 0)} bản "
                    f"(mới nhất {int(age_min) if age_min is not None else '?'}p trước, DB {local.get('db_size_pretty', 'N/A')})"
                )
            elif local.get("last_error"):
                local_desc = f"Local LỖI: {str(local['last_error'])[:80]}"
            else:
                local_desc = "Local: Chưa có bản backup (.dump) nào"

            if gdrive.get("enabled"):
                if gdrive.get("last_error"):
                    gd_desc = f"Drive LỖI: {str(gdrive['last_error'])[:60]}"
                elif gdrive.get("last_success_at"):
                    gd_desc = f"Drive: OK ({gdrive.get('last_age_hours', '?')}h trước)"
                else:
                    gd_desc = "Drive: Đã bật, chờ upload đầu tiên"
            else:
                gd_desc = "Drive: Chưa bật Tầng 2"

            disk_pct = disk.get("percent_used", 0)
            disk_desc = f"Ổ {disk.get('mount', 'C:\\')} {disk_pct}% ({disk.get('free_gb', '?')} GB trống)"
            stale_note = " · Watcher trễ >15p" if ov.get("telemetry_stale") else ""

            if overall == "healthy" and not ov.get("telemetry_stale"):
                comp_status = "UP"
            elif overall in ("warning", "critical") or ov.get("telemetry_stale") or not latest:
                comp_status = "DEGRADED"
            else:
                comp_status = "DEGRADED"

            return ComponentHealth(
                name=name,
                status=comp_status,
                details=f"{local_desc} · {gd_desc} · {disk_desc}{stale_note}",
            )
        except Exception as exc:
            return ComponentHealth(
                name=name,
                status="DEGRADED",
                details=f"Không thể đọc trạng thái Backup: {str(exc)[:100]}",
            )


backup_monitor_service = BackupMonitorService()
