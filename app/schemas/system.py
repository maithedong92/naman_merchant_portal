from datetime import datetime
from typing import Any, Dict, List, Literal, Optional
from pydantic import BaseModel, ConfigDict, Field

from app.models.operational_error import ErrorSeverity, ErrorStatus
from app.schemas.common import PaginationMeta


class OperationalErrorResponse(BaseModel):
    """Schema for individual operational error log entries."""
    model_config = ConfigDict(from_attributes=True)

    id: str
    error_code: str
    severity: ErrorSeverity
    module: str
    message: str
    stack_trace: Optional[str] = None
    endpoint: Optional[str] = None
    http_method: Optional[str] = None
    http_status_code: Optional[int] = None
    client_ip: Optional[str] = None
    user_id: Optional[str] = None
    request_payload: Optional[Dict[str, Any]] = None
    resolution_status: ErrorStatus
    resolved_by: Optional[str] = None
    resolved_at: Optional[datetime] = None
    resolution_notes: Optional[str] = None
    occurrence_count: int = 1
    last_occurred_at: Optional[datetime] = None
    created_at: Optional[datetime] = None
    updated_at: Optional[datetime] = None


class OperationalErrorResolveRequest(BaseModel):
    """Schema for marking an error incident as resolved."""
    resolution_notes: str = Field(..., min_length=3, description="Ghi chú nguyên nhân và giải pháp đã thực hiện")
    resolved_by: Optional[str] = Field(None, description="Tên hoặc mã người xử lý sự cố")


class OperationalErrorIgnoreRequest(BaseModel):
    """Schema for marking an error incident as ignored."""
    resolution_notes: Optional[str] = Field("Đã xác nhận bỏ qua cảnh báo.", description="Lý do bỏ qua cảnh báo")


class OperationalErrorBulkActionRequest(BaseModel):
    """Schema for bulk resolving or ignoring filtered operational errors."""
    action: Literal["RESOLVED", "IGNORED"] = Field(..., description="Trạng thái đích (RESOLVED hoặc IGNORED)")
    resolution_notes: str = Field(..., min_length=3, description="Ghi chú nguyên nhân/giải pháp xử lý hàng loạt")
    error_ids: Optional[List[str]] = None
    severity: Optional[ErrorSeverity] = None
    module: Optional[str] = None
    error_code: Optional[str] = None
    current_status: Optional[ErrorStatus] = None


class SystemErrorSummary(BaseModel):
    """Summary metrics of operational errors."""
    total_errors: int = 0
    open_errors: int = 0
    investigating_errors: int = 0
    resolved_errors: int = 0
    critical_errors: int = 0
    errors_today: int = 0


class ComponentHealth(BaseModel):
    """Health indicator for an individual sub-system or integration."""
    name: str
    status: str  # "UP", "DEGRADED", "DOWN", "CONFIG_REQUIRED"
    latency_ms: Optional[float] = None
    details: Optional[str] = None


class SystemHealthResponse(BaseModel):
    """Overall system health and operations overview."""
    status: str  # "HEALTHY", "WARNING", "CRITICAL"
    uptime_seconds: float
    app_version: str
    environment: str
    components: List[ComponentHealth]
    error_summary: SystemErrorSummary
    timestamp: datetime


class DailyAuditFindingItem(BaseModel):
    """Single check outcome within a full-system daily anomaly audit."""
    check_code: str
    group: str
    module: str
    severity: str  # "OK", "WARNING", "CRITICAL"
    title: str
    summary: str
    affected_count: int = 0
    samples: List[Dict[str, Any]] = Field(default_factory=list)
    recommendation: str = ""


class DailyAuditReportSummary(BaseModel):
    """Compact summary row for daily anomaly audit execution history."""
    model_config = ConfigDict(from_attributes=True)

    id: str
    audit_date: str
    trigger_type: str
    triggered_by: Optional[str] = None
    status: str
    overall_status: str
    started_at: datetime
    completed_at: Optional[datetime] = None
    duration_seconds: Optional[float] = None
    total_checks: int = 0
    passed_checks: int = 0
    warning_checks: int = 0
    critical_checks: int = 0
    total_anomalies: int = 0
    error_message: Optional[str] = None


class DailyAuditReportDetail(DailyAuditReportSummary):
    """Full audit report including group summary stats and per-check findings."""
    summary_json: Optional[Dict[str, Any]] = None
    findings_json: Optional[List[Dict[str, Any]]] = None


class DailyAuditScheduleStatus(BaseModel):
    """Current daily 04:00 AM audit schedule telemetry."""
    enabled: bool
    hour: int
    minute: int
    timezone: str
    schedule_label: str
    worker_running: bool
    next_run_at: Optional[datetime] = None
    active_running_report_id: Optional[str] = None


class DailyAuditListResponse(BaseModel):
    """Paginated list of daily anomaly audit reports plus schedule metadata."""
    schedule: DailyAuditScheduleStatus
    items: List[DailyAuditReportSummary]
    meta: PaginationMeta
