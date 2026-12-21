import asyncio
import hashlib
import logging
import os
import re
import time
from datetime import datetime, timedelta, timezone
from typing import Any, Dict, List, Optional, Tuple

from sqlalchemy import desc, func, or_, select, text, update
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.orm.attributes import flag_modified

from app.core.config import get_settings
from app.core.exceptions import NotFoundError
from app.models.haravan_order import HaravanOrder
from app.models.inventory import StoreInventory
from app.models.operational_error import ErrorSeverity, ErrorStatus, OperationalErrorLog
from app.schemas.system import (
    ComponentHealth,
    SystemErrorSummary,
    SystemHealthResponse,
)

logger = logging.getLogger("naman_portal.error_service")
settings = get_settings()

START_TIME = time.time()

_UUID_RE = re.compile(
    r"\b[0-9a-fA-F]{8}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{12}\b"
)
_ORDER_CODE_RE = re.compile(
    r"(?:#NA\d+|NAM-[A-Z0-9-]+|\b\d{5}-\d{6,}\b|\b\d{6}[A-Z0-9]{6,}\b)"
)
_HEX_ADDR_RE = re.compile(r"\b0x[0-9a-fA-F]+\b")
_QUOTED_ID_RE = re.compile(r"'[A-Za-z0-9_-]{4,}'")
_LONG_NUM_RE = re.compile(r"\b\d{5,}\b")
_FLOAT_RE = re.compile(r"\b\d+\.\d+\b")

_TEXT_BEARER_RE = re.compile(
    r"(?i)(authorization\s*[:=]\s*['\"]?(?:bearer|basic)\s+)(?!\[REDACTED\])([^\s'\",;}\]]+)"
)
_TEXT_KV_QUOTED_RE = re.compile(
    r"(?i)\b(access_token|refresh_token|partner_key|api_key|app_key|client_secret|password|secret|sign)\s*=\s*(['\"])([^'\"]+)\2"
)
_TEXT_KV_UNQUOTED_RE = re.compile(
    r"(?i)\b(access_token|refresh_token|partner_key|api_key|app_key|client_secret|password|secret|sign)\s*=\s*([^\s&'\",;}\]]+)"
)
_TEXT_JSON_KV_RE = re.compile(
    r"(?i)(['\"]?(?:access_token|refresh_token|partner_key|api_key|app_key|client_secret|password|secret|sign)['\"]?\s*:\s*['\"])([^'\"]+)(['\"])"
)

_SENSITIVE_KEY_TOKENS = {
    "password",
    "token",
    "secret",
    "access_token",
    "refresh_token",
    "authorization",
    "api_key",
    "app_key",
    "client_secret",
    "partner_key",
    "sign",
}

DEDUP_WINDOW_HOURS = 24
SPIKE_WINDOW_MINUTES = 15
SPIKE_THRESHOLD_COUNT = 10
MAX_RECENT_SAMPLES = 5


def redact_sensitive_text(value: Optional[str]) -> Optional[str]:
    """Redact Bearer credentials, tokens, passwords, and secrets in arbitrary log strings."""
    if not value or not isinstance(value, str):
        return value
    redacted = _TEXT_BEARER_RE.sub(r"\1[REDACTED]", value)
    redacted = _TEXT_KV_QUOTED_RE.sub(r"\1=\2[REDACTED]\2", redacted)
    redacted = _TEXT_KV_UNQUOTED_RE.sub(r"\1=[REDACTED]", redacted)
    redacted = _TEXT_JSON_KV_RE.sub(r"\1[REDACTED]\3", redacted)
    return redacted


def sanitize_payload(payload: Optional[Any]) -> Optional[Any]:
    """Recursively remove sensitive credential keys before storing payload in logs."""
    if payload is None:
        return None
    if isinstance(payload, dict):
        clean: Dict[str, Any] = {}
        for k, v in payload.items():
            key_l = str(k).lower()
            if any(s in key_l for s in _SENSITIVE_KEY_TOKENS):
                clean[k] = "****** [REDACTED]"
            else:
                clean[k] = sanitize_payload(v)
        return clean
    if isinstance(payload, list):
        return [sanitize_payload(item) for item in payload[:20]]
    if isinstance(payload, str):
        return redact_sensitive_text(payload)
    return payload


def normalize_error_message(message: Optional[str]) -> str:
    """
    Strip per-instance dynamic values (UUIDs, order codes, SKUs, timestamps, decimals)
    so recurring root causes collapse into one deduplicated incident fingerprint.
    """
    raw = str(message or "").strip()
    if not raw:
        return ""
    norm = _UUID_RE.sub("<UUID>", raw)
    norm = _ORDER_CODE_RE.sub("<ORDER>", norm)
    norm = _HEX_ADDR_RE.sub("<ADDR>", norm)
    norm = _QUOTED_ID_RE.sub("'<ID>'", norm)
    norm = _FLOAT_RE.sub("<FLOAT>", norm)
    norm = _LONG_NUM_RE.sub("<NUM>", norm)
    return re.sub(r"\s+", " ", norm).strip()


def _build_error_fingerprint(module: str, error_code: str, endpoint: Optional[str], message: str) -> str:
    norm_msg = normalize_error_message(message)
    basis = f"{module.upper()}:{error_code}:{(endpoint or '').strip()}:{norm_msg[:180]}"
    return hashlib.sha256(basis.encode("utf-8")).hexdigest()


def _merge_payload_sample(
    existing_payload: Optional[Dict[str, Any]],
    new_payload: Optional[Dict[str, Any]],
    message: str,
    now: datetime,
) -> Dict[str, Any]:
    """Maintain bounded recent samples + 15-minute burst counter on deduplicated errors."""
    base = dict(existing_payload) if isinstance(existing_payload, dict) else {}
    samples = list(base.get("recent_samples") or [])
    sample_entry: Dict[str, Any] = {"at": now.isoformat(), "message": (message or "")[:240]}
    if isinstance(new_payload, dict) and new_payload:
        sample_entry["data"] = {k: v for k, v in new_payload.items() if k != "recent_samples"}
    samples.append(sample_entry)
    base["recent_samples"] = samples[-MAX_RECENT_SAMPLES:]

    cutoff = now - timedelta(minutes=SPIKE_WINDOW_MINUTES)
    raw_bursts = list(base.get("burst_timestamps") or [])
    kept_bursts: List[str] = []
    for ts_str in raw_bursts:
        try:
            dt = datetime.fromisoformat(str(ts_str).replace("Z", "+00:00"))
            if dt.tzinfo is None:
                dt = dt.replace(tzinfo=timezone.utc)
            if dt >= cutoff:
                kept_bursts.append(dt.isoformat())
        except Exception:
            continue
    kept_bursts.append(now.isoformat())
    base["burst_timestamps"] = kept_bursts[-25:]
    base["is_spike"] = len(kept_bursts) >= SPIKE_THRESHOLD_COUNT
    return base


class ErrorService:
    """Service handling operational error ingestion, smart deduplication, resolution, and live health checks."""

    async def log_error(
        self,
        db: AsyncSession,
        error_code: str,
        message: str,
        severity: ErrorSeverity = ErrorSeverity.ERROR,
        module: str = "CORE",
        stack_trace: Optional[str] = None,
        endpoint: Optional[str] = None,
        http_method: Optional[str] = None,
        http_status_code: Optional[int] = None,
        client_ip: Optional[str] = None,
        user_id: Optional[str] = None,
        request_payload: Optional[Dict[str, Any]] = None,
    ) -> OperationalErrorLog:
        """
        Record an operational error incident.
        Uses normalized message fingerprinting + 24h dedup window + burst spike detection.
        """
        now = datetime.now(timezone.utc)
        norm_module = str(module or "CORE").upper().strip() or "CORE"
        safe_message = redact_sensitive_text(message) or "Lỗi hệ thống không xác định"
        safe_stack = redact_sensitive_text(stack_trace)
        cleaned_payload = sanitize_payload(request_payload)
        error_hash = _build_error_fingerprint(norm_module, error_code, endpoint, safe_message)

        try:
            dedup_cutoff = now - timedelta(hours=DEDUP_WINDOW_HOURS)
            stmt = (
                select(OperationalErrorLog)
                .where(
                    OperationalErrorLog.error_hash == error_hash,
                    OperationalErrorLog.resolution_status.in_(
                        [ErrorStatus.OPEN.value, ErrorStatus.INVESTIGATING.value]
                    ),
                    OperationalErrorLog.last_occurred_at >= dedup_cutoff,
                )
                .order_by(desc(OperationalErrorLog.last_occurred_at))
                .limit(1)
            )
            result = await db.execute(stmt)
            existing = result.scalars().first()

            if existing:
                existing.occurrence_count += 1
                existing.last_occurred_at = now
                existing.message = safe_message
                if safe_stack and not existing.stack_trace:
                    existing.stack_trace = safe_stack
                if http_status_code:
                    existing.http_status_code = http_status_code
                merged_payload = _merge_payload_sample(
                    existing.request_payload if isinstance(existing.request_payload, dict) else {},
                    cleaned_payload if isinstance(cleaned_payload, dict) else None,
                    safe_message,
                    now,
                )
                existing.request_payload = merged_payload
                try:
                    flag_modified(existing, "request_payload")
                except Exception:
                    pass
                await db.commit()
                await db.refresh(existing)
                if merged_payload.get("is_spike"):
                    logger.warning(
                        f"[SPIKE DETECTED] [{norm_module}] {error_code} occurred {existing.occurrence_count}x "
                        f"(>= {SPIKE_THRESHOLD_COUNT} in {SPIKE_WINDOW_MINUTES}m)"
                    )
                return existing

            initial_payload = (
                dict(cleaned_payload)
                if isinstance(cleaned_payload, dict)
                else ({"raw": cleaned_payload} if cleaned_payload is not None else {})
            )
            initial_payload["burst_timestamps"] = [now.isoformat()]
            initial_payload["is_spike"] = False

            new_log = OperationalErrorLog(
                error_code=error_code,
                severity=severity.value if isinstance(severity, ErrorSeverity) else severity,
                module=norm_module,
                message=safe_message,
                stack_trace=safe_stack,
                endpoint=endpoint,
                http_method=http_method,
                http_status_code=http_status_code,
                client_ip=client_ip,
                user_id=user_id,
                request_payload=initial_payload,
                resolution_status=ErrorStatus.OPEN.value,
                occurrence_count=1,
                error_hash=error_hash,
                last_occurred_at=now,
            )
            db.add(new_log)
            await db.commit()
            await db.refresh(new_log)
            logger.error(
                f"[INCIDENT LOGGED] [{severity}] [{norm_module}] {error_code}: {safe_message[:200]} (id={new_log.id})"
            )
            return new_log
        except Exception as ex:
            logger.critical(f"Lỗi nghiêm trọng khi lưu OperationalErrorLog vào DB: {str(ex)}")
            try:
                await db.rollback()
            except Exception:
                pass
            return OperationalErrorLog(
                error_code=error_code,
                severity=severity.value if isinstance(severity, ErrorSeverity) else severity,
                module=norm_module,
                message=safe_message,
            )

    async def list_errors(
        self,
        db: AsyncSession,
        severity: Optional[ErrorSeverity] = None,
        module: Optional[str] = None,
        status: Optional[ErrorStatus] = None,
        search: Optional[str] = None,
        page: int = 1,
        page_size: int = 50,
    ) -> Tuple[List[OperationalErrorLog], int]:
        """Fetch operational incident logs with filtering and pagination."""
        query = select(OperationalErrorLog)

        if severity:
            query = query.where(OperationalErrorLog.severity == severity.value)
        if module:
            query = query.where(OperationalErrorLog.module == module.upper())
        if status:
            query = query.where(OperationalErrorLog.resolution_status == status.value)
        if search:
            kw = f"%{search.strip()}%"
            query = query.where(
                or_(
                    OperationalErrorLog.error_code.ilike(kw),
                    OperationalErrorLog.message.ilike(kw),
                    OperationalErrorLog.endpoint.ilike(kw),
                )
            )

        count_stmt = select(func.count()).select_from(query.subquery())
        total = (await db.execute(count_stmt)).scalar() or 0

        offset = (page - 1) * page_size
        stmt = query.order_by(desc(OperationalErrorLog.last_occurred_at)).offset(offset).limit(page_size)
        result = await db.execute(stmt)
        return list(result.scalars().all()), total

    async def get_error_by_id(self, db: AsyncSession, error_id: str) -> OperationalErrorLog:
        """Get details of a single incident."""
        stmt = select(OperationalErrorLog).where(OperationalErrorLog.id == error_id)
        result = await db.execute(stmt)
        error_log = result.scalar_one_or_none()
        if not error_log:
            raise NotFoundError("OperationalErrorLog", error_id)
        return error_log

    async def resolve_error(
        self,
        db: AsyncSession,
        error_id: str,
        resolution_notes: str,
        resolved_by: Optional[str] = None,
    ) -> OperationalErrorLog:
        """Mark an incident as RESOLVED with resolution notes."""
        error_log = await self.get_error_by_id(db, error_id)
        now = datetime.now(timezone.utc)

        error_log.resolution_status = ErrorStatus.RESOLVED.value
        error_log.resolution_notes = resolution_notes.strip()
        error_log.resolved_by = resolved_by or "Admin"
        error_log.resolved_at = now

        await db.commit()
        await db.refresh(error_log)
        logger.info(f"Đã xử lý xong sự cố #{error_id} bởi '{error_log.resolved_by}'")
        return error_log

    async def ignore_error(
        self,
        db: AsyncSession,
        error_id: str,
        resolution_notes: Optional[str] = None,
        resolved_by: Optional[str] = None,
    ) -> OperationalErrorLog:
        """Mark an incident as IGNORED with optional notes."""
        error_log = await self.get_error_by_id(db, error_id)
        now = datetime.now(timezone.utc)

        error_log.resolution_status = ErrorStatus.IGNORED.value
        error_log.resolution_notes = (resolution_notes or "Đã xác nhận bỏ qua cảnh báo.").strip()
        error_log.resolved_by = resolved_by or "Admin"
        error_log.resolved_at = now

        await db.commit()
        await db.refresh(error_log)
        return error_log

    async def reopen_error(self, db: AsyncSession, error_id: str) -> OperationalErrorLog:
        """Reopen an incident back to INVESTIGATING status."""
        error_log = await self.get_error_by_id(db, error_id)
        error_log.resolution_status = ErrorStatus.INVESTIGATING.value
        await db.commit()
        await db.refresh(error_log)
        return error_log

    async def auto_resolve_by_code(
        self,
        db: AsyncSession,
        module: str,
        error_code: str,
        resolution_notes: str,
        resolved_by: str = "AUTO_RECOVERY",
    ) -> int:
        """Automatically resolve open incidents matching module+error_code when recovery is verified."""
        now = datetime.now(timezone.utc)
        stmt = (
            update(OperationalErrorLog)
            .where(
                OperationalErrorLog.module == module.upper(),
                OperationalErrorLog.error_code == error_code,
                OperationalErrorLog.resolution_status.in_(
                    [ErrorStatus.OPEN.value, ErrorStatus.INVESTIGATING.value]
                ),
            )
            .values(
                resolution_status=ErrorStatus.RESOLVED.value,
                resolution_notes=resolution_notes.strip(),
                resolved_by=resolved_by,
                resolved_at=now,
            )
        )
        res = await db.execute(stmt)
        await db.commit()
        count = int(res.rowcount or 0)
        if count > 0:
            logger.info(f"[AUTO_RECOVERY] Đã tự đóng {count} sự cố {module}:{error_code}")
        return count

    async def bulk_update_status(
        self,
        db: AsyncSession,
        target_status: ErrorStatus,
        resolution_notes: str,
        resolved_by: str,
        error_ids: Optional[List[str]] = None,
        severity: Optional[ErrorSeverity] = None,
        module: Optional[str] = None,
        error_code: Optional[str] = None,
        current_status: Optional[ErrorStatus] = None,
    ) -> int:
        """Bulk mark filtered or selected incidents as RESOLVED or IGNORED."""
        now = datetime.now(timezone.utc)
        stmt = update(OperationalErrorLog)

        if error_ids:
            stmt = stmt.where(OperationalErrorLog.id.in_(error_ids))
        if severity:
            stmt = stmt.where(OperationalErrorLog.severity == severity.value)
        if module:
            stmt = stmt.where(OperationalErrorLog.module == module.upper())
        if error_code:
            stmt = stmt.where(OperationalErrorLog.error_code == error_code)
        if current_status:
            stmt = stmt.where(OperationalErrorLog.resolution_status == current_status.value)
        else:
            stmt = stmt.where(
                OperationalErrorLog.resolution_status.in_(
                    [ErrorStatus.OPEN.value, ErrorStatus.INVESTIGATING.value]
                )
            )

        stmt = stmt.values(
            resolution_status=target_status.value,
            resolution_notes=resolution_notes.strip(),
            resolved_by=resolved_by,
            resolved_at=now,
        )
        res = await db.execute(stmt)
        await db.commit()
        return int(res.rowcount or 0)

    async def _count_recent_channel_errors(
        self, db: AsyncSession, module: str, cutoff: datetime
    ) -> int:
        stmt = select(func.count(OperationalErrorLog.id)).where(
            OperationalErrorLog.module == module.upper(),
            OperationalErrorLog.severity.in_([ErrorSeverity.ERROR.value, ErrorSeverity.CRITICAL.value]),
            OperationalErrorLog.resolution_status.in_(
                [ErrorStatus.OPEN.value, ErrorStatus.INVESTIGATING.value]
            ),
            OperationalErrorLog.last_occurred_at >= cutoff,
        )
        return int((await db.execute(stmt)).scalar() or 0)

    async def report_worker_failure(
        self,
        module: str,
        worker_name: str,
        error_code: str,
        error_message: str,
        consecutive_failures: int,
        stack_trace: Optional[str] = None,
    ) -> None:
        """Persist a background worker failure incident using an isolated DB session."""
        from app.core.database import AsyncSessionLocal

        severity = ErrorSeverity.CRITICAL if consecutive_failures >= 3 else ErrorSeverity.ERROR
        try:
            async with AsyncSessionLocal() as session:
                await self.log_error(
                    db=session,
                    error_code=error_code,
                    message=error_message,
                    severity=severity,
                    module=module,
                    stack_trace=stack_trace,
                    endpoint=f"worker:{worker_name}",
                    http_method="BACKGROUND",
                    request_payload={
                        "worker": worker_name,
                        "consecutive_failures": consecutive_failures,
                    },
                )
        except Exception as log_ex:
            logger.warning(f"Không thể ghi nhật ký lỗi worker '{worker_name}': {log_ex}")

    async def report_worker_recovery(
        self,
        module: str,
        error_code: str,
        resolution_notes: str,
    ) -> None:
        """Auto-resolve open worker failure incidents after a clean sync cycle."""
        from app.core.database import AsyncSessionLocal

        try:
            async with AsyncSessionLocal() as session:
                await self.auto_resolve_by_code(
                    db=session,
                    module=module,
                    error_code=error_code,
                    resolution_notes=resolution_notes,
                )
        except Exception as log_ex:
            logger.debug(f"Auto-resolve skipped for worker {module}:{error_code}: {log_ex}")

    async def get_system_health(self, db: AsyncSession) -> SystemHealthResponse:
        """Check live connectivity to PostgreSQL, ERP Stock, Channels, and Workers."""
        now = datetime.now(timezone.utc)
        components: List[ComponentHealth] = []
        recent_probe_cutoff = now - timedelta(minutes=30)
        is_test_env = (
            str(settings.ENVIRONMENT).lower() == "test"
            or os.environ.get("ENVIRONMENT", "").lower() == "test"
        )

        # 1. PostgreSQL Local DB probe
        db_start = time.perf_counter()
        try:
            await db.execute(text("SELECT 1"))
            db_latency = round((time.perf_counter() - db_start) * 1000, 2)
            components.append(
                ComponentHealth(
                    name="PostgreSQL Local Database",
                    status="UP",
                    latency_ms=db_latency,
                    details=f"Kết nối thành công (Pool size: {settings.DB_POOL_SIZE})",
                )
            )
        except Exception as ex:
            components.append(
                ComponentHealth(
                    name="PostgreSQL Local Database",
                    status="DOWN",
                    details=f"Không thể kết nối cơ sở dữ liệu: {str(ex)[:120]}",
                )
            )

        # 2. Poppies ERP & Kho CTTK (PostgreSQL) probe
        erp_start = time.perf_counter()
        try:
            inv_count = int((await db.execute(select(func.count(StoreInventory.id)))).scalar() or 0)
            hrv_count = int((await db.execute(select(func.count(HaravanOrder.id)))).scalar() or 0)
            erp_latency = round((time.perf_counter() - erp_start) * 1000, 2)
            if is_test_env:
                components.append(
                    ComponentHealth(
                        name="Poppies ERP & Kho CTTK (PostgreSQL)",
                        status="UP",
                        latency_ms=erp_latency,
                        details=f"Test mode: tồn kho ERP PostgreSQL sẵn sàng ({inv_count:,} tồn kho · {hrv_count:,} đơn Haravan)",
                    )
                )
            elif inv_count > 0:
                components.append(
                    ComponentHealth(
                        name="Poppies ERP & Kho CTTK (PostgreSQL)",
                        status="UP",
                        latency_ms=erp_latency,
                        details=f"Tồn kho ERP PostgreSQL sẵn sàng ({inv_count:,} bản ghi tồn kho · {hrv_count:,} đơn Haravan)",
                    )
                )
            else:
                components.append(
                    ComponentHealth(
                        name="Poppies ERP & Kho CTTK (PostgreSQL)",
                        status="DEGRADED",
                        latency_ms=erp_latency,
                        details="Chưa có dữ liệu tồn kho CTTK trong PostgreSQL (kiểm tra Poppies Sync Worker)",
                    )
                )
        except Exception as erp_ex:
            components.append(
                ComponentHealth(
                    name="Poppies ERP & Kho CTTK (PostgreSQL)",
                    status="DOWN",
                    details=f"Truy vấn tồn kho ERP PostgreSQL thất bại: {str(erp_ex)[:120]}",
                )
            )

        # 3. ShopeeFood Partner S2S API (credentials + recent 30m error probe)
        if settings.SHOPEEFOOD_ENABLED:
            if not settings.SHOPEEFOOD_APP_ID:
                sf_status = "CONFIG_REQUIRED"
                sf_details = "Thiếu cấu hình SHOPEEFOOD_APP_ID"
            else:
                sf_err_cnt = 0
                try:
                    sf_err_cnt = await self._count_recent_channel_errors(db, "SHOPEEFOOD", recent_probe_cutoff)
                except Exception:
                    pass
                sf_status = "DEGRADED" if sf_err_cnt > 0 else "UP"
                sf_details = (
                    f"Phát hiện {sf_err_cnt} lỗi mở trong 30 phút qua"
                    if sf_err_cnt > 0
                    else f"Base URL: {settings.SHOPEEFOOD_BASE_URL} (App ID: {settings.SHOPEEFOOD_APP_ID})"
                )
            components.append(
                ComponentHealth(name="ShopeeFood Partner S2S API", status=sf_status, details=sf_details)
            )

        # 4. GrabMart Partner POS API (credentials + recent 30m error probe)
        if settings.GRABMART_ENABLED:
            has_creds = bool(settings.GRABMART_CLIENT_ID and settings.GRABMART_CLIENT_SECRET)
            if not has_creds:
                gm_status = "CONFIG_REQUIRED"
                gm_details = "Thiếu thông tin OAuth GrabMart"
            else:
                gm_err_cnt = 0
                try:
                    gm_err_cnt = await self._count_recent_channel_errors(db, "GRABMART", recent_probe_cutoff)
                except Exception:
                    pass
                gm_status = "DEGRADED" if gm_err_cnt > 0 else "UP"
                gm_details = (
                    f"Phát hiện {gm_err_cnt} lỗi mở trong 30 phút qua"
                    if gm_err_cnt > 0
                    else f"Base URL: {settings.GRABMART_BASE_URL} (Scope: {settings.GRABMART_SCOPE})"
                )
            components.append(
                ComponentHealth(name="GrabMart Partner POS API", status=gm_status, details=gm_details)
            )

        # 5. ShopeeMart Open Platform API v2 (OAuth token freshness + shop count)
        if settings.SHOPEEMART_ENABLED:
            has_shopee_creds = bool(settings.SHOPEEMART_PARTNER_ID and settings.SHOPEEMART_PARTNER_KEY)
            if not has_shopee_creds:
                sm_status = "CONFIG_REQUIRED"
                sm_details = "Thiếu cấu hình SHOPEEMART_PARTNER_ID / KEY"
            else:
                try:
                    from app.modules.shopeemart.service import shopeemart_client

                    if not is_test_env:
                        await shopeemart_client.hydrate_from_db(db)
                    now_ts = time.time()
                    valid_expirations: List[float] = []
                    for entry in (shopeemart_client._token_cache or {}).values():
                        if not isinstance(entry, dict) or entry.get("unlinked"):
                            continue
                        tok = str(entry.get("access_token") or "").strip()
                        exp_ts = float(entry.get("expires_at") or 0.0)
                        if tok and exp_ts > now_ts:
                            valid_expirations.append(exp_ts)
                    if is_test_env and not valid_expirations:
                        sm_status = "UP"
                        sm_details = f"Base URL: {settings.SHOPEEMART_BASE_URL} (Test mode)"
                    elif not valid_expirations:
                        sm_status = "DEGRADED"
                        sm_details = "Chưa có phiên OAuth ShopeeMart còn hiệu lực — cần cấp quyền lại"
                    else:
                        min_ttl_min = int(max(0.0, (min(valid_expirations) - now_ts) / 60.0))
                        sm_status = "DEGRADED" if min_ttl_min < 30 else "UP"
                        sm_details = (
                            f"{len(valid_expirations)} gian hàng đã ủy quyền · "
                            f"Token ngắn nhất còn ~{min_ttl_min} phút"
                        )
                        try:
                            ship_m = shopeemart_client.get_ship_order_metrics()
                            if ship_m.get("attempted", 0) > 0 or ship_m.get("skipped_total", 0) > 0:
                                sm_details += (
                                    f" · ship_order hôm nay: {ship_m['succeeded']}/{ship_m['attempted']} "
                                    f"({ship_m['success_rate_pct']:.1f}%, chặn trước lỗi: {ship_m['skipped_total']})"
                                )
                                if ship_m.get("attempted", 0) >= 5 and ship_m.get("success_rate_pct", 100.0) < 90.0:
                                    sm_status = "DEGRADED"
                        except Exception:
                            pass
                except Exception as sm_ex:
                    sm_status = "DEGRADED"
                    sm_details = f"Không thể kiểm tra token ShopeeMart: {str(sm_ex)[:100]}"
            components.append(
                ComponentHealth(name="ShopeeMart Open Platform API v2", status=sm_status, details=sm_details)
            )

        # 6. Background Sync Workers (health & consecutive failure telemetry)
        try:
            from app.modules.haravan.sync_worker import haravan_sync_worker
            from app.services.daily_audit_worker import daily_audit_worker
            from app.services.grabmart_sync_worker import grabmart_sync_worker
            from app.services.poppies_sync_worker import poppies_sync_worker
            from app.services.shopeemart_sync_worker import shopeemart_sync_worker

            workers = [
                ("Haravan", haravan_sync_worker),
                ("Poppies", poppies_sync_worker),
                ("ShopeeMart", shopeemart_sync_worker),
                ("GrabMart", grabmart_sync_worker),
                ("DailyAudit 04:00", daily_audit_worker),
            ]
            total_workers = len(workers)
            running_count = sum(1 for _, w in workers if getattr(w, "_is_running", False))
            failing = [
                f"{name} ({getattr(w, 'last_error', None) or getattr(w, '_last_error', None)})"
                for name, w in workers
                if (getattr(w, "last_error", None) or getattr(w, "_last_error", None))
                or int(getattr(w, "consecutive_failures", 0) or 0) > 0
            ]
            if failing:
                w_status = "DEGRADED"
                w_details = f"{running_count}/{total_workers} worker chạy · Lỗi: {'; '.join(failing)[:160]}"
            elif is_test_env and running_count == 0:
                w_status = "UP"
                w_details = f"{total_workers} background workers sẵn sàng (Test mode)"
            else:
                w_status = "UP" if running_count >= 1 else "DEGRADED"
                w_details = f"{running_count}/{total_workers} worker đang chạy ổn định (không có lỗi)"
        except Exception as w_ex:
            w_status = "DEGRADED"
            w_details = f"Không thể đọc trạng thái worker: {str(w_ex)[:100]}"

        components.append(
            ComponentHealth(name="Background Sync Workers", status=w_status, details=w_details)
        )

        # 6b. Haravan Inventory Sync (Arito Direct) dedicated telemetry
        try:
            from app.modules.haravan.inventory_worker import haravan_inventory_sync_worker
            from app.services.arito_sql_client import arito_sql_client

            hrv_inv_err = getattr(haravan_inventory_sync_worker, "last_error", None)
            hrv_inv_fails = int(
                getattr(haravan_inventory_sync_worker, "consecutive_failures", 0) or 0
            )
            hrv_inv_running = bool(
                getattr(haravan_inventory_sync_worker, "_is_running", False)
            )
            hrv_inv_enabled = bool(
                getattr(settings, "HARAVAN_INVENTORY_SYNC_ENABLED", True)
            )
            arito_configured = bool(arito_sql_client.is_configured())

            if hrv_inv_err or hrv_inv_fails > 0:
                hi_status = "DEGRADED"
                hi_details = (
                    f"Lỗi đồng bộ tồn kho Haravan ({hrv_inv_fails} lần liên tiếp): "
                    f"{str(hrv_inv_err or 'unknown')[:140]}"
                )
            elif is_test_env:
                hi_status = "UP"
                hi_details = "Haravan Inventory Sync sẵn sàng (Test mode)"
            elif not hrv_inv_enabled:
                hi_status = "UP"
                hi_details = "Đã tắt cấu hình HARAVAN_INVENTORY_SYNC_ENABLED=False"
            else:
                hi_status = "UP"
                hi_details = (
                    f"Worker {'đang chạy' if hrv_inv_running else 'đang chờ'} · "
                    f"Arito SQL {'đã cấu hình' if arito_configured else 'chưa bật'}"
                )
        except Exception as hi_ex:
            hi_status = "DEGRADED"
            hi_details = f"Không thể đọc trạng thái Haravan Inventory Sync: {str(hi_ex)[:100]}"

        components.append(
            ComponentHealth(
                name="Haravan Inventory Sync (Arito Direct)",
                status=hi_status,
                details=hi_details,
            )
        )

        # 6c. Shopee Mall Open Platform API v2 (SHOPEE) dedicated telemetry
        try:
            from app.modules.shopee.client import shopee_mall_client
            from app.modules.shopee.sync_worker import shopee_sync_worker

            sm_configured = bool(shopee_mall_client.is_configured)
            sm_shop_id = shopee_mall_client.get_active_shop_id()
            sm_connected = bool(sm_shop_id and shopee_mall_client.has_valid_token(sm_shop_id))
            sm_err = getattr(shopee_sync_worker, "last_error", None)
            sm_fails = int(getattr(shopee_sync_worker, "consecutive_failures", 0) or 0)
            sm_running = bool(getattr(shopee_sync_worker, "_is_running", False))

            if sm_err or sm_fails > 0:
                sh_status = "DEGRADED"
                sh_details = f"Lỗi Shopee Mall worker ({sm_fails} lần): {str(sm_err or 'unknown')[:140]}"
            elif is_test_env:
                sh_status = "UP"
                sh_details = "Shopee Mall API sẵn sàng (Test mode)"
            elif not sm_configured:
                sh_status = "UP"
                sh_details = "Chưa cấu hình SHOPEE_PARTNER_ID / SHOPEE_PARTNER_KEY (Dry-Run an toàn)"
            elif not sm_connected:
                sh_status = "DEGRADED"
                sh_details = f"Partner {shopee_mall_client.partner_id} chưa ủy quyền OAuth Shop"
            else:
                sh_status = "UP"
                sh_details = (
                    f"Shop {sm_shop_id} đã kết nối OAuth · "
                    f"Worker {'đang chạy' if sm_running else 'đang chờ'}"
                )
        except Exception as sh_ex:
            sh_status = "DEGRADED"
            sh_details = f"Không thể đọc trạng thái Shopee Mall: {str(sh_ex)[:100]}"

        components.append(
            ComponentHealth(
                name="Shopee Mall API (SHOPEE)",
                status=sh_status,
                details=sh_details,
            )
        )

        # 6d. Haravan Customer Directory Sync dedicated telemetry
        try:
            from app.modules.haravan.customer_worker import haravan_customer_worker

            hc_err = getattr(haravan_customer_worker, "last_error", None)
            hc_fails = int(
                getattr(haravan_customer_worker, "consecutive_failures", 0) or 0
            )
            hc_running = bool(
                getattr(haravan_customer_worker, "_is_running", False)
            )
            hc_enabled = bool(getattr(settings, "HARAVAN_ENABLED", True))

            if hc_err or hc_fails > 0:
                hc_status = "DEGRADED"
                hc_details = (
                    f"Lỗi đồng bộ khách hàng Haravan ({hc_fails} lần liên tiếp): "
                    f"{str(hc_err or 'unknown')[:140]}"
                )
            elif is_test_env:
                hc_status = "UP"
                hc_details = "Haravan Customer Directory Sync sẵn sàng (Test mode)"
            elif not hc_enabled:
                hc_status = "UP"
                hc_details = "Đã tắt cấu hình HARAVAN_ENABLED=False"
            else:
                hc_status = "UP"
                hc_details = (
                    f"Worker {'đang chạy' if hc_running else 'đang chờ'} "
                    "(Hybrid Seed + Backfill + Incremental 10m)"
                )
        except Exception as hc_ex:
            hc_status = "DEGRADED"
            hc_details = f"Không thể đọc trạng thái Haravan Customer Sync: {str(hc_ex)[:100]}"

        components.append(
            ComponentHealth(
                name="Haravan Customer Directory Sync",
                status=hc_status,
                details=hc_details,
            )
        )

        # 6e. Backup & Disaster Recovery (Local PG + Offsite Google Drive) telemetry
        try:
            from app.services.backup_monitor_service import BackupMonitorService

            backup_comp = await BackupMonitorService.get_health_component(
                db, is_test_env=is_test_env
            )
            components.append(backup_comp)
        except Exception as bk_ex:
            components.append(
                ComponentHealth(
                    name="Backup & Disaster Recovery (Local + Google Drive)",
                    status="DEGRADED",
                    details=f"Không thể đọc trạng thái Backup: {str(bk_ex)[:100]}",
                )
            )

        # 7. Aggregate Error Log Counts
        today_start = datetime(now.year, now.month, now.day, tzinfo=timezone.utc)
        try:
            total_errors = (await db.execute(select(func.count(OperationalErrorLog.id)))).scalar() or 0
            open_errors = (
                await db.execute(
                    select(func.count(OperationalErrorLog.id)).where(
                        OperationalErrorLog.resolution_status == ErrorStatus.OPEN.value
                    )
                )
            ).scalar() or 0
            investigating_errors = (
                await db.execute(
                    select(func.count(OperationalErrorLog.id)).where(
                        OperationalErrorLog.resolution_status == ErrorStatus.INVESTIGATING.value
                    )
                )
            ).scalar() or 0
            resolved_errors = (
                await db.execute(
                    select(func.count(OperationalErrorLog.id)).where(
                        OperationalErrorLog.resolution_status == ErrorStatus.RESOLVED.value
                    )
                )
            ).scalar() or 0
            critical_errors = (
                await db.execute(
                    select(func.count(OperationalErrorLog.id)).where(
                        OperationalErrorLog.severity == ErrorSeverity.CRITICAL.value,
                        OperationalErrorLog.resolution_status.in_(
                            [ErrorStatus.OPEN.value, ErrorStatus.INVESTIGATING.value]
                        ),
                    )
                )
            ).scalar() or 0
            errors_today = (
                await db.execute(
                    select(func.count(OperationalErrorLog.id)).where(
                        OperationalErrorLog.last_occurred_at >= today_start
                    )
                )
            ).scalar() or 0

            error_summary = SystemErrorSummary(
                total_errors=total_errors,
                open_errors=open_errors,
                investigating_errors=investigating_errors,
                resolved_errors=resolved_errors,
                critical_errors=critical_errors,
                errors_today=errors_today,
            )
        except Exception as ex:
            logger.warning(f"Không thể đếm số liệu sự cố: {str(ex)}")
            error_summary = SystemErrorSummary()

        has_down = any(c.status == "DOWN" for c in components)
        has_degraded = any(c.status == "DEGRADED" for c in components)

        if has_down or error_summary.critical_errors > 0:
            overall_status = "CRITICAL"
        elif has_degraded or error_summary.open_errors > 0 or error_summary.investigating_errors > 0:
            overall_status = "WARNING"
        else:
            overall_status = "HEALTHY"

        uptime = round(time.time() - START_TIME, 1)

        return SystemHealthResponse(
            status=overall_status,
            uptime_seconds=uptime,
            app_version=settings.APP_VERSION,
            environment=settings.ENVIRONMENT,
            components=components,
            error_summary=error_summary,
            timestamp=now,
        )


error_service = ErrorService()
