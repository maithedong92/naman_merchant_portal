"""Admin Backup & Disaster Recovery Monitor API endpoints (SUPER_ADMIN only)."""

from __future__ import annotations

from typing import Any, Dict, Optional

from fastapi import APIRouter, Depends, Request, status
from pydantic import BaseModel
from sqlalchemy.ext.asyncio import AsyncSession

from app.api.deps import get_client_ip_and_ua, require_super_admin
from app.core.database import get_db
from app.core.responses import APIResponse
from app.models.user import User
from app.services.backup_monitor_service import BackupMonitorService

router = APIRouter(prefix="/admin", tags=["Backup & Disaster Recovery"])


class GdriveBackupSettingsUpdate(BaseModel):
    enabled: bool = False
    client_id: Optional[str] = None
    client_secret: Optional[str] = None
    clear_client_secret: bool = False
    token: Optional[str] = None
    clear_token: bool = False
    remote_folder: Optional[str] = None
    root_folder_id: Optional[str] = None


class GdriveBackupTestRequest(BaseModel):
    client_id: Optional[str] = None
    client_secret: Optional[str] = None
    token: Optional[str] = None


@router.get(
    "/backup-status",
    response_model=APIResponse[Dict[str, Any]],
    summary="Tổng quan giám sát Backup (Local PostgreSQL + Offsite Google Drive + Disk + Logs)",
)
async def get_backup_status(
    db: AsyncSession = Depends(get_db),
    current_admin: User = Depends(require_super_admin),
):
    data = await BackupMonitorService.get_backup_overview(db)
    return APIResponse.ok(data=data, message="Lấy trạng thái giám sát Backup thành công.")


@router.post(
    "/backup-status/trigger-local",
    status_code=status.HTTP_202_ACCEPTED,
    response_model=APIResponse[Dict[str, Any]],
    summary="Kích hoạt chạy Backup Local PostgreSQL thủ công (cooldown 300s)",
)
async def trigger_local_backup(
    request: Request,
    db: AsyncSession = Depends(get_db),
    current_admin: User = Depends(require_super_admin),
):
    client_ip, user_agent = get_client_ip_and_ua(request)
    data = await BackupMonitorService.trigger_local_backup(
        db,
        current_admin,
        client_ip=client_ip,
        user_agent=user_agent,
    )
    return APIResponse.ok(data=data, message=data.get("message", "Đã gửi lệnh Backup Local."))


@router.post(
    "/backup-status/trigger-gdrive",
    status_code=status.HTTP_202_ACCEPTED,
    response_model=APIResponse[Dict[str, Any]],
    summary="Kích hoạt upload bản backup PostgreSQL mới nhất lên Google Drive ngay",
)
async def trigger_gdrive_backup(
    request: Request,
    db: AsyncSession = Depends(get_db),
    current_admin: User = Depends(require_super_admin),
):
    client_ip, user_agent = get_client_ip_and_ua(request)
    data = await BackupMonitorService.trigger_gdrive_backup(
        db,
        current_admin,
        client_ip=client_ip,
        user_agent=user_agent,
    )
    return APIResponse.ok(data=data, message=data.get("message", "Đã kích hoạt Backup Google Drive."))


@router.get(
    "/backup-status/gdrive-settings",
    response_model=APIResponse[Dict[str, Any]],
    summary="Đọc cấu hình Google Drive Offsite Backup (đã che bí mật)",
)
async def get_gdrive_backup_settings(
    db: AsyncSession = Depends(get_db),
    current_admin: User = Depends(require_super_admin),
):
    data = await BackupMonitorService.get_gdrive_backup_settings(db)
    return APIResponse.ok(data=data, message="Lấy cấu hình Google Drive Backup thành công.")


@router.put(
    "/backup-status/gdrive-settings",
    response_model=APIResponse[Dict[str, Any]],
    summary="Lưu cấu hình Google Drive Token/OAuth (mã hóa Fernet trong DB)",
)
async def update_gdrive_backup_settings(
    payload: GdriveBackupSettingsUpdate,
    request: Request,
    db: AsyncSession = Depends(get_db),
    current_admin: User = Depends(require_super_admin),
):
    client_ip, user_agent = get_client_ip_and_ua(request)
    data = await BackupMonitorService.update_gdrive_backup_settings(
        db,
        current_admin,
        enabled=payload.enabled,
        client_id=payload.client_id,
        client_secret=payload.client_secret,
        clear_client_secret=payload.clear_client_secret,
        token=payload.token,
        clear_token=payload.clear_token,
        remote_folder=payload.remote_folder,
        root_folder_id=payload.root_folder_id,
        client_ip=client_ip,
        user_agent=user_agent,
    )
    return APIResponse.ok(data=data, message="Đã lưu cấu hình sao lưu Google Drive thành công.")


@router.post(
    "/backup-status/gdrive-settings/test",
    response_model=APIResponse[Dict[str, Any]],
    summary="Kiểm tra kết nối Google Drive OAuth & dung lượng thực tế",
)
async def test_gdrive_backup_settings(
    payload: GdriveBackupTestRequest,
    db: AsyncSession = Depends(get_db),
    current_admin: User = Depends(require_super_admin),
):
    data = await BackupMonitorService.test_gdrive_backup_settings(
        db,
        client_id=payload.client_id,
        client_secret=payload.client_secret,
        token=payload.token,
    )
    return APIResponse.ok(data=data, message=data.get("message", "Đã kiểm tra kết nối Google Drive."))
