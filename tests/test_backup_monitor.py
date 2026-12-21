import asyncio
import hashlib
import json
from datetime import datetime, timedelta, timezone
from types import SimpleNamespace

import pytest
from fastapi import HTTPException
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker, create_async_engine

from app.api.deps import require_super_admin
from app.core.database import Base
from app.core.exceptions import ForbiddenError
from app.models.backup import BackupConfig
from app.models.user import AuditSecurityLog, User, UserRole
from app.services.backup_gdrive_worker import BackupGdriveWorker
from app.services.backup_monitor_service import (
    BACKUP_GDRIVE_CONFIG_KEY,
    DEFAULT_GDRIVE_REMOTE_FOLDER,
    VN_TZ,
    BackupMonitorService,
    decrypt_secret,
    encrypt_secret,
    normalize_gdrive_remote_folder,
    normalize_gdrive_root_folder_id,
    parse_gdrive_token_input,
)
from scripts.ump_backup_host import resolve_db_params


async def _make_async_db():
    engine = create_async_engine("sqlite+aiosqlite:///:memory:")
    async with engine.begin() as conn:
        await conn.run_sync(
            lambda sync_conn: Base.metadata.create_all(
                sync_conn,
                tables=[BackupConfig.__table__, AuditSecurityLog.__table__],
            )
        )
    factory = async_sessionmaker(engine, class_=AsyncSession, expire_on_commit=False)
    return engine, factory


def _fake_admin():
    return SimpleNamespace(
        id="admin-1",
        username="superadmin",
        role=UserRole.SUPER_ADMIN.value,
        is_superuser=True,
    )


def test_smart_token_parser_accepts_refresh_token_and_rclone_json_and_rejects_bad_inputs():
    # 1. Plain OAuth Playground refresh token
    tok_json, tok_obj = parse_gdrive_token_input("1//04abcdef1234567890_refresh_token_sample")
    assert tok_obj["refresh_token"] == "1//04abcdef1234567890_refresh_token_sample"
    assert json.loads(tok_json)["refresh_token"] == "1//04abcdef1234567890_refresh_token_sample"

    # 2. rclone authorize JSON wrapped in paste markers
    rclone_paste = (
        "Paste the following into your remote machine --->\n"
        '{"access_token":"ya29.a0abc","token_type":"Bearer","refresh_token":"1//04rclone_tok_1234567890","expiry":"2026-12-21T16:00:00+07:00"}\n'
        "<---End paste"
    )
    tok_json2, tok_obj2 = parse_gdrive_token_input(rclone_paste)
    assert tok_obj2["refresh_token"] == "1//04rclone_tok_1234567890"
    assert json.loads(tok_json2)["token_type"] == "Bearer"

    # 3. Reject short-lived access token (ya29...)
    with pytest.raises(HTTPException) as exc1:
        parse_gdrive_token_input("ya29.a0AfH6SMC_short_lived_access_token_xyz")
    assert exc1.value.status_code == 400
    assert "Access Token" in exc1.value.detail

    # 4. Reject JSON missing refresh_token
    with pytest.raises(HTTPException) as exc2:
        parse_gdrive_token_input('{"access_token":"ya29.only","token_type":"Bearer"}')
    assert exc2.value.status_code == 400
    assert "refresh_token" in exc2.value.detail


def test_path_and_folder_id_validation_blocks_traversal_and_injection():
    assert normalize_gdrive_remote_folder(None) == DEFAULT_GDRIVE_REMOTE_FOLDER
    assert normalize_gdrive_remote_folder("BACKUP/NAMAN_UMP/pg/") == "/BACKUP/NAMAN_UMP/pg"
    assert normalize_gdrive_root_folder_id("1AbCdEfGhIjKlMnOpQrStUvWxYz_123") == "1AbCdEfGhIjKlMnOpQrStUvWxYz_123"

    with pytest.raises(HTTPException):
        normalize_gdrive_remote_folder("/BACKUP/../etc/passwd")
    with pytest.raises(HTTPException):
        normalize_gdrive_remote_folder("/BACKUP/bad;rm -rf /")
    with pytest.raises(HTTPException):
        normalize_gdrive_root_folder_id("short")
    with pytest.raises(HTTPException):
        normalize_gdrive_root_folder_id("bad\ninjection_12345")


def test_update_gdrive_settings_encrypts_secrets_and_masks_api_and_audit(tmp_path, monkeypatch):
    monkeypatch.setenv("BACKUP_ROOT_DIR", str(tmp_path))

    async def _run():
        engine, factory = await _make_async_db()
        admin = _fake_admin()
        raw_secret = "GOCSPX-super-secret-value-9999"
        raw_refresh = "1//04_super_secret_refresh_token_value_9999"

        try:
            async with factory() as db:
                with pytest.raises(HTTPException):
                    await BackupMonitorService.update_gdrive_backup_settings(
                        db,
                        admin,
                        enabled=True,
                        client_id="abc\n[injected]",
                        client_secret=raw_secret,
                        token=raw_refresh,
                    )

                res = await BackupMonitorService.update_gdrive_backup_settings(
                    db,
                    admin,
                    enabled=True,
                    client_id="123456.apps.googleusercontent.com",
                    client_secret=raw_secret,
                    token=raw_refresh,
                    remote_folder="/BACKUP/NAMAN_UMP/postgresql",
                )

                assert res["enabled"] is True
                assert res["has_client_secret"] is True
                assert res["has_token"] is True
                assert raw_secret not in json.dumps(res)
                assert raw_refresh not in json.dumps(res)
                assert res["client_secret_masked"].endswith("9999")
                assert res["token_masked"].endswith("9999")

                row = (
                    await db.execute(
                        select(BackupConfig).where(BackupConfig.config_key == BACKUP_GDRIVE_CONFIG_KEY)
                    )
                ).scalar_one()
                assert str(row.value_json["client_secret"]).startswith("enc:v1:")
                assert str(row.value_json["token_json"]).startswith("enc:v1:")
                assert raw_secret not in json.dumps(row.value_json)
                assert raw_refresh not in json.dumps(row.value_json)
                assert decrypt_secret(row.value_json["client_secret"]) == raw_secret
                assert encrypt_secret(raw_secret).startswith("enc:v1:")

                audit = (
                    await db.execute(
                        select(AuditSecurityLog).where(
                            AuditSecurityLog.event_type == "BACKUP_GDRIVE_CONFIG_UPDATE"
                        )
                    )
                ).scalar_one()
                assert raw_secret not in (audit.details or "")
                assert raw_refresh not in (audit.details or "")
        finally:
            await engine.dispose()

    asyncio.run(_run())


def test_gdrive_connection_test_quota_states_and_invalid_grant(tmp_path, monkeypatch):
    monkeypatch.setenv("BACKUP_ROOT_DIR", str(tmp_path))

    class FakeResp:
        def __init__(self, status_code, data):
            self.status_code = status_code
            self._data = data
            self.text = json.dumps(data)

        def json(self):
            return self._data

    async def _run():
        engine, factory = await _make_async_db()
        admin = _fake_admin()
        try:
            async with factory() as db:
                await BackupMonitorService.update_gdrive_backup_settings(
                    db,
                    admin,
                    enabled=True,
                    client_id="cid-123.apps.googleusercontent.com",
                    client_secret="GOCSPX-secret-123456",
                    token="1//04_valid_refresh_token_1234567890",
                )

                mode = {"post": "ok", "get": "healthy"}

                class FakeClient:
                    async def __aenter__(self):
                        return self

                    async def __aexit__(self, *args):
                        return False

                    async def post(self, url, **kw):
                        if mode["post"] == "invalid_grant":
                            return FakeResp(
                                400,
                                {
                                    "error": "invalid_grant",
                                    "error_description": "Token has been expired or revoked.",
                                },
                            )
                        return FakeResp(200, {"access_token": "ya29.fresh"})

                    async def get(self, url, **kw):
                        if mode["get"] == "full":
                            return FakeResp(
                                200,
                                {
                                    "user": {"emailAddress": "full@namanmarket.com", "displayName": "Full Drive"},
                                    "storageQuota": {
                                        "limit": str(15 * 1024**3),
                                        "usage": str(int(14.8 * 1024**3)),
                                    },
                                },
                            )
                        return FakeResp(
                            200,
                            {
                                "user": {"emailAddress": "backup@namanmarket.com", "displayName": "Nam An Backup"},
                                "storageQuota": {
                                    "limit": str(15 * 1024**3),
                                    "usage": str(2 * 1024**3),
                                },
                            },
                        )

                monkeypatch.setattr(BackupMonitorService, "_create_http_client", lambda timeout=20.0: FakeClient())

                # 1. Healthy quota
                res_ok = await BackupMonitorService.test_gdrive_backup_settings(db)
                assert res_ok["ok"] is True
                assert res_ok["account_email"] == "backup@namanmarket.com"
                assert res_ok["quota_free_gb"] == 13.0
                assert res_ok["quota_warning"] is False

                # 2. Nearly full (< 0.5 GB free -> ok=False)
                mode["get"] = "full"
                res_full = await BackupMonitorService.test_gdrive_backup_settings(db)
                assert res_full["ok"] is False
                assert res_full["quota_warning"] is True

                # 3. invalid_grant returns Publish Production hint
                mode["post"] = "invalid_grant"
                res_err = await BackupMonitorService.test_gdrive_backup_settings(db)
                assert res_err["ok"] is False
                assert "Publish Production" in res_err["message"]
        finally:
            await engine.dispose()

    asyncio.run(_run())


def test_trigger_local_cooldown_and_gdrive_resumable_upload(tmp_path, monkeypatch):
    monkeypatch.setenv("BACKUP_ROOT_DIR", str(tmp_path))

    class FakeResp:
        def __init__(self, status_code, data=None, headers=None):
            self.status_code = status_code
            self._data = data or {}
            self.headers = headers or {}
            self.text = json.dumps(self._data)

        def json(self):
            return self._data

    async def _run():
        engine, factory = await _make_async_db()
        admin = _fake_admin()
        try:
            async with factory() as db:
                # 1. Trigger local backup + overlap + cooldown
                t1 = await BackupMonitorService.trigger_local_backup(db, admin)
                assert t1["accepted"] is True
                trig_file = tmp_path / "state" / "trigger_request.json"
                assert trig_file.is_file()

                with pytest.raises(HTTPException) as exc_dup:
                    await BackupMonitorService.trigger_local_backup(db, admin)
                assert exc_dup.value.status_code == 409

                trig_file.unlink()
                with pytest.raises(HTTPException) as exc_cd:
                    await BackupMonitorService.trigger_local_backup(db, admin)
                assert exc_cd.value.status_code == 429

                # 2. Seed local dump + sha256 and test Google Drive resumable upload + MD5 verify
                dump_dir = tmp_path / "local" / "hourly"
                dump_dir.mkdir(parents=True, exist_ok=True)
                dump_file = dump_dir / "naman_ump_hourly_20261221_200000.dump"
                dump_bytes = b"PGDMP-fake-ump-backup-content-1234567890"
                dump_file.write_bytes(dump_bytes)
                dump_md5 = hashlib.md5(dump_bytes).hexdigest()
                sha_file = dump_file.with_suffix(".dump.sha256")
                sha_bytes = f"{hashlib.sha256(dump_bytes).hexdigest()}  {dump_file.name}\n".encode("utf-8")
                sha_file.write_bytes(sha_bytes)
                sha_md5 = hashlib.md5(sha_bytes).hexdigest()

                await BackupMonitorService.update_gdrive_backup_settings(
                    db,
                    admin,
                    enabled=True,
                    client_id="cid-123.apps.googleusercontent.com",
                    client_secret="GOCSPX-secret-123456",
                    token="1//04_valid_refresh_token_1234567890",
                    remote_folder="/BACKUP/NAMAN_UMP/postgresql",
                )

                uploaded_files = []

                class FakeUploadClient:
                    async def __aenter__(self):
                        return self

                    async def __aexit__(self, *args):
                        return False

                    async def post(self, url, **kw):
                        if "oauth2.googleapis.com/token" in url:
                            return FakeResp(200, {"access_token": "ya29.fresh"})
                        if "upload/drive/v3/files" in url:
                            fname = kw["json"]["name"]
                            return FakeResp(200, {}, headers={"Location": f"https://upload.example/{fname}"})
                        return FakeResp(200, {"id": "folder_id_1", "name": kw["json"]["name"]})

                    async def get(self, url, **kw):
                        return FakeResp(200, {"files": []})

                    async def put(self, url, **kw):
                        fname = url.rsplit("/", 1)[-1]
                        data = kw["content"]
                        uploaded_files.append((fname, len(data)))
                        md5 = dump_md5 if fname.endswith(".dump") else sha_md5
                        return FakeResp(
                            200,
                            {"id": f"file_{fname}", "name": fname, "size": str(len(data)), "md5Checksum": md5},
                        )

                    async def delete(self, url, **kw):
                        return FakeResp(204, {})

                monkeypatch.setattr(BackupMonitorService, "_create_http_client", lambda timeout=120.0: FakeUploadClient())

                res = await BackupMonitorService.run_gdrive_offsite_backup(db, kind="manual", actor="superadmin")
                assert res["ok"] is True
                assert len(uploaded_files) == 2
                assert uploaded_files[0][0] == dump_file.name

                ov = await BackupMonitorService.get_backup_overview(db)
                assert ov["local"]["total_files"] == 1
                assert ov["gdrive"]["status"] == "healthy"
                assert ov["gdrive"]["last_file_name"] == dump_file.name
                assert "[SUCCESS]" in ov["logs"]["gdrive"]

                # Health component test mode vs live overview mode
                comp_test = await BackupMonitorService.get_health_component(db, is_test_env=True)
                assert comp_test.status == "UP"
                comp_live = await BackupMonitorService.get_health_component(db, is_test_env=False)
                assert "Local: 1 bản" in comp_live.details
                assert "Drive: OK" in comp_live.details
        finally:
            await engine.dispose()

    asyncio.run(_run())


def test_host_script_resolves_database_url_and_maps_docker_host():
    host, port, user, password, dbname = resolve_db_params(
        {
            "DATABASE_URL": "postgresql+asyncpg://naman_admin:P%40ss%232026@host.docker.internal:6767/naman_ump_prod"
        }
    )
    assert host == "127.0.0.1"
    assert port == "6767"
    assert user == "naman_admin"
    assert password == "P@ss#2026"
    assert dbname == "naman_ump_prod"


def test_gdrive_worker_due_kind_schedule_logic():
    # 02:30 ICT without daily run today -> daily
    dt_daily = datetime(2026, 12, 21, 2, 30, tzinfo=VN_TZ).astimezone(timezone.utc)
    assert BackupGdriveWorker._decide_due_kind(dt_daily, {}) == "daily"

    # 02:45 ICT after daily already ran today -> None (within 6h)
    recent_iso = (dt_daily - timedelta(minutes=15)).isoformat()
    assert (
        BackupGdriveWorker._decide_due_kind(
            dt_daily,
            {"last_daily_success_date": "2026-12-21", "last_success_at": recent_iso},
        )
        is None
    )

    # 10:00 ICT after >6h -> intraday
    dt_intraday = datetime(2026, 12, 21, 10, 0, tzinfo=VN_TZ).astimezone(timezone.utc)
    old_iso = (dt_intraday - timedelta(hours=6, minutes=5)).isoformat()
    assert BackupGdriveWorker._decide_due_kind(dt_intraday, {"last_success_at": old_iso}) == "intraday"


def test_require_super_admin_rejects_non_super_admin():
    staff = User(
        username="staff01",
        hashed_password="x",
        role=UserRole.STAFF.value,
        is_superuser=False,
        is_active=True,
    )
    with pytest.raises(ForbiddenError):
        asyncio.run(require_super_admin(current_user=staff))

    sa = User(
        username="admin",
        hashed_password="x",
        role=UserRole.SUPER_ADMIN.value,
        is_superuser=True,
        is_active=True,
    )
    assert asyncio.run(require_super_admin(current_user=sa)) is sa
