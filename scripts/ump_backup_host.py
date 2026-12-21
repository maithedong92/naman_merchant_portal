"""Windows Host Backup Watcher & Telemetry Collector for Nam An Merchant Portal (UMP).

Intended to run every 1 minute via Windows Scheduled Task `NamAnUMP_BackupWatcher`:
1. Consumes `data/backups/state/trigger_request.json` (strictly whitelisted `local_backup`,
   zero user input passed to subprocess, `shell=False`).
2. Runs scheduled hourly (~59m) and daily (`02:05` ICT) PostgreSQL native `pg_dump.exe -Fc -Z 6`.
3. Verifies every dump with `pg_restore.exe --list` (>= 5 TOC entries) + SHA-256 checksum & enforces retention.
4. Writes atomic `data/backups/state/backup_status.json` with host disk usage (`C:\\`) & health telemetry.
"""

from __future__ import annotations

import argparse
import hashlib
import json
import os
import shutil
import subprocess
import sys
import tempfile
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any, Dict, Optional, Tuple
from urllib.parse import unquote, urlparse

VN_TZ = timezone(timedelta(hours=7))
APP_ROOT = Path(os.environ.get("NAMAN_UMP_APP_ROOT", r"C:\uploadIMG\docker\ump"))
_ENV_BACKUP_ROOT = os.environ.get("BACKUP_ROOT_DIR", "").strip()
BACKUP_ROOT = Path(_ENV_BACKUP_ROOT) if _ENV_BACKUP_ROOT else (APP_ROOT / "data" / "backups")
STATE_DIR = BACKUP_ROOT / "state"
LOGS_DIR = BACKUP_ROOT / "logs"
LOCAL_DIR = BACKUP_ROOT / "local"

RETENTION_LIMITS = {
    "hourly": 24,
    "daily": 14,
    "manual": 10,
}


def ensure_dirs() -> None:
    STATE_DIR.mkdir(parents=True, exist_ok=True)
    LOGS_DIR.mkdir(parents=True, exist_ok=True)
    for kind in RETENTION_LIMITS:
        (LOCAL_DIR / kind).mkdir(parents=True, exist_ok=True)


def append_log(message: str) -> None:
    ts = datetime.now(VN_TZ).strftime("%Y-%m-%d %H:%M:%S+07:00")
    with open(LOGS_DIR / "local_backup.log", "a", encoding="utf-8") as fh:
        fh.write(f"[{ts}] {message}\n")


def read_json(path: Path) -> Dict[str, Any]:
    if not path.is_file():
        return {}
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
        return data if isinstance(data, dict) else {}
    except Exception:
        return {}


def write_json_atomic(path: Path, payload: Dict[str, Any]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    fd, tmp = tempfile.mkstemp(prefix=".tmp_", suffix=".json", dir=str(path.parent))
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as fh:
            json.dump(payload, fh, ensure_ascii=False, indent=2)
        os.replace(tmp, path)
    finally:
        if os.path.exists(tmp):
            try:
                os.unlink(tmp)
            except OSError:
                pass


def load_env_file(env_path: Path) -> Dict[str, str]:
    vals: Dict[str, str] = {}
    if not env_path.is_file():
        return vals
    for line in env_path.read_text(encoding="utf-8", errors="replace").splitlines():
        s = line.strip()
        if not s or s.startswith("#") or "=" not in s:
            continue
        k, v = s.split("=", 1)
        k = k.strip()
        v = v.strip()
        is_quoted = (len(v) >= 2) and ((v[0] == '"' and v[-1] == '"') or (v[0] == "'" and v[-1] == "'"))
        if is_quoted:
            v = v[1:-1]
        elif " #" in v:
            v = v.split(" #", 1)[0].strip()
        vals[k] = v
    return vals


def resolve_db_params(env_vals: Dict[str, str]) -> Tuple[str, str, str, str, str]:
    """Parse PostgreSQL connection settings from DATABASE_URL (primary) or DB_* env vars."""
    db_url = (env_vals.get("DATABASE_URL") or os.environ.get("DATABASE_URL") or "").strip()
    if db_url:
        normalized = db_url.replace("postgresql+asyncpg://", "postgresql://").replace(
            "postgresql+psycopg2://", "postgresql://"
        )
        parsed = urlparse(normalized)
        host = (parsed.hostname or "127.0.0.1").strip()
        port = str(parsed.port or 5432)
        user = unquote(parsed.username or "postgres")
        password = unquote(parsed.password or "")
        dbname = unquote((parsed.path or "").lstrip("/")) or "naman_merchant_portal"
    else:
        host = (env_vals.get("DB_HOST") or "127.0.0.1").strip()
        port = str(env_vals.get("DB_PORT") or "5432").strip()
        user = (env_vals.get("DB_USER") or "postgres").strip()
        password = env_vals.get("DB_PASSWORD") or ""
        dbname = (env_vals.get("DB_NAME") or "naman_merchant_portal").strip()

    if host.lower() in ("host.docker.internal", "103.175.248.250", "localhost", ""):
        host = "127.0.0.1"
    return host, port, user, password, dbname


def find_pg_tool(tool_name: str) -> str:
    found = shutil.which(tool_name)
    if found:
        return found
    for ver in ("18", "17", "16", "15", "14"):
        cand = Path(rf"C:\Program Files\PostgreSQL\{ver}\bin\{tool_name}.exe")
        if cand.is_file():
            return str(cand)
    raise FileNotFoundError(f"Không tìm thấy {tool_name}.exe trên máy chủ PostgreSQL.")


def sha256_file(path: Path) -> str:
    h = hashlib.sha256()
    with open(path, "rb") as fh:
        for chunk in iter(lambda: fh.read(1024 * 1024), b""):
            h.update(chunk)
    return h.hexdigest()


def prune_local_retention(kind: str) -> int:
    limit = RETENTION_LIMITS.get(kind, 14)
    folder = LOCAL_DIR / kind
    dumps = sorted(folder.glob("*.dump"), key=lambda p: p.stat().st_mtime, reverse=True)
    removed = 0
    for old in dumps[limit:]:
        try:
            old.unlink(missing_ok=True)
            old.with_suffix(".dump.sha256").unlink(missing_ok=True)
            removed += 1
        except OSError:
            pass
    return removed


def run_local_pg_dump(kind: str, requested_by: str = "scheduler") -> Dict[str, Any]:
    lock_file = STATE_DIR / "local_backup.lock"
    if lock_file.is_file():
        age_sec = (
            datetime.now(timezone.utc) - datetime.fromtimestamp(lock_file.stat().st_mtime, tz=timezone.utc)
        ).total_seconds()
        if age_sec < 1800:
            return {"ok": False, "skipped": True, "message": "Lock active"}
        lock_file.unlink(missing_ok=True)

    lock_file.write_text(datetime.now(VN_TZ).isoformat(), encoding="utf-8")
    started_at = datetime.now(VN_TZ).isoformat()
    try:
        env_vals = load_env_file(APP_ROOT / ".env")
        db_host, db_port, db_user, db_pass, db_name = resolve_db_params(env_vals)

        pg_dump = find_pg_tool("pg_dump")
        pg_restore = find_pg_tool("pg_restore")

        ts_tag = datetime.now(VN_TZ).strftime("%Y%m%d_%H%M%S")
        target_dir = LOCAL_DIR / kind
        target_dir.mkdir(parents=True, exist_ok=True)
        final_dump = target_dir / f"naman_ump_{kind}_{ts_tag}.dump"
        tmp_dump = target_dir / f".tmp_{final_dump.name}"

        append_log(
            f"[START] Chạy pg_dump ({kind}, by={requested_by}) DB={db_name}@{db_host}:{db_port} -> {final_dump.name}"
        )
        child_env = os.environ.copy()
        child_env["PGPASSWORD"] = db_pass

        dump_proc = subprocess.run(
            [
                pg_dump,
                "-h",
                db_host,
                "-p",
                str(db_port),
                "-U",
                db_user,
                "-d",
                db_name,
                "-Fc",
                "-Z",
                "6",
                "-f",
                str(tmp_dump),
            ],
            env=child_env,
            capture_output=True,
            text=True,
            timeout=600,
            shell=False,
        )
        if dump_proc.returncode != 0:
            err = (dump_proc.stderr or dump_proc.stdout or "pg_dump failed").strip()[:300]
            tmp_dump.unlink(missing_ok=True)
            raise RuntimeError(f"pg_dump mã lỗi {dump_proc.returncode}: {err}")

        # Verify TOC integrity via pg_restore --list
        verify_proc = subprocess.run(
            [pg_restore, "--list", str(tmp_dump)],
            capture_output=True,
            text=True,
            timeout=120,
            shell=False,
        )
        toc_lines = [
            ln for ln in (verify_proc.stdout or "").splitlines() if ln.strip() and not ln.strip().startswith(";")
        ]
        if verify_proc.returncode != 0 or len(toc_lines) < 5:
            tmp_dump.unlink(missing_ok=True)
            raise RuntimeError(
                f"Xác minh pg_restore --list thất bại (rc={verify_proc.returncode}, toc={len(toc_lines)})"
            )

        os.replace(tmp_dump, final_dump)
        digest = sha256_file(final_dump)
        final_dump.with_suffix(".dump.sha256").write_text(f"{digest}  {final_dump.name}\n", encoding="utf-8")
        pruned = prune_local_retention(kind)
        size_bytes = final_dump.stat().st_size
        finished_at = datetime.now(VN_TZ).isoformat()

        append_log(
            f"[SUCCESS] Dump thành công '{final_dump.name}' "
            f"({size_bytes} bytes, toc_entries={len(toc_lines)}, sha256={digest[:12]}..., pruned={pruned})."
        )
        return {
            "ok": True,
            "file_name": final_dump.name,
            "size_bytes": size_bytes,
            "started_at": started_at,
            "finished_at": finished_at,
            "error": None,
        }
    except Exception as exc:
        err = str(exc)[:400]
        append_log(f"[ERROR] Backup Local ({kind}) thất bại: {err}")
        return {
            "ok": False,
            "started_at": started_at,
            "finished_at": datetime.now(VN_TZ).isoformat(),
            "error": err,
        }
    finally:
        lock_file.unlink(missing_ok=True)


def collect_and_write_status(last_run_result: Optional[Dict[str, Any]] = None) -> Dict[str, Any]:
    status_path = STATE_DIR / "backup_status.json"
    prev = read_json(status_path)

    drive_root = str(APP_ROOT.anchor or "C:\\")
    du = shutil.disk_usage(drive_root)
    disk_info = {
        "mount": drive_root,
        "total_gb": round(du.total / (1024**3), 1),
        "used_gb": round(du.used / (1024**3), 1),
        "free_gb": round(du.free / (1024**3), 1),
        "percent_used": round((du.used / du.total) * 100, 1) if du.total else 0.0,
    }

    now_iso = datetime.now(VN_TZ).isoformat()
    payload = {
        "collected_at": now_iso,
        "host": os.environ.get("COMPUTERNAME", "naman-vps"),
        "disk": disk_info,
        "local_last_run_at": (last_run_result or {}).get("finished_at") or prev.get("local_last_run_at"),
        "local_last_success_at": (
            last_run_result["finished_at"]
            if (last_run_result and last_run_result.get("ok"))
            else prev.get("local_last_success_at")
        ),
        "local_last_error": (
            last_run_result.get("error")
            if (last_run_result is not None and not last_run_result.get("skipped"))
            else prev.get("local_last_error")
        ),
    }
    write_json_atomic(status_path, payload)
    return payload


def should_run_scheduled(kind: str) -> bool:
    now_vn = datetime.now(VN_TZ)
    dumps = sorted((LOCAL_DIR / kind).glob("*.dump"), key=lambda p: p.stat().st_mtime, reverse=True)
    if kind == "daily":
        if now_vn.hour != 2 or now_vn.minute < 5:
            return False
        if dumps:
            last_dt = datetime.fromtimestamp(dumps[0].stat().st_mtime, tz=VN_TZ)
            if last_dt.date() == now_vn.date():
                return False
        return True
    if kind == "hourly":
        if not dumps:
            return True
        last_dt = datetime.fromtimestamp(dumps[0].stat().st_mtime, tz=VN_TZ)
        return (now_vn - last_dt).total_seconds() >= 3540
    return False


def main() -> int:
    parser = argparse.ArgumentParser()
    parser.add_argument("--force-local", choices=["manual", "hourly", "daily"], default=None)
    args = parser.parse_args()

    ensure_dirs()
    last_res: Optional[Dict[str, Any]] = None

    # 1. Force run if requested via CLI
    if args.force_local:
        last_res = run_local_pg_dump(args.force_local, requested_by="cli")
    else:
        # 2. Check whitelisted trigger_request.json
        trig_file = STATE_DIR / "trigger_request.json"
        if trig_file.is_file():
            trig = read_json(trig_file)
            trig_file.unlink(missing_ok=True)
            action = str(trig.get("action") or "").strip()
            actor = str(trig.get("requested_by") or "admin").strip()[:64]
            if action == "local_backup":
                last_res = run_local_pg_dump("manual", requested_by=actor)
        # 3. Scheduled daily / hourly backups
        if last_res is None:
            if should_run_scheduled("daily"):
                last_res = run_local_pg_dump("daily", requested_by="scheduled_daily")
            elif should_run_scheduled("hourly"):
                last_res = run_local_pg_dump("hourly", requested_by="scheduled_hourly")

    collect_and_write_status(last_res)
    return 0


if __name__ == "__main__":
    sys.exit(main())
