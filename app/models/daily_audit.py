from datetime import datetime, timezone
from typing import Optional

from sqlalchemy import DateTime, Float, Index, Integer, JSON, String, Text
from sqlalchemy.orm import Mapped, mapped_column

from app.core.database import Base
from app.models.base import TimestampMixin, generate_uuid


class DailyAuditReport(Base, TimestampMixin):
    """Persisted result of a scheduled (04:00 AM ICT) or manual full-system anomaly audit."""

    __tablename__ = "daily_audit_reports"
    __table_args__ = (
        Index("ix_daily_audit_reports_audit_date", "audit_date"),
        Index("ix_daily_audit_reports_started_at", "started_at"),
        Index("ix_daily_audit_reports_status_trigger", "status", "trigger_type"),
    )

    id: Mapped[str] = mapped_column(String(36), primary_key=True, default=generate_uuid)
    audit_date: Mapped[str] = mapped_column(
        String(10),
        nullable=False,
        comment="YYYY-MM-DD in Asia/Ho_Chi_Minh",
    )
    trigger_type: Mapped[str] = mapped_column(
        String(20),
        default="SCHEDULED",
        nullable=False,
        comment="SCHEDULED or MANUAL",
    )
    triggered_by: Mapped[Optional[str]] = mapped_column(
        String(100),
        nullable=True,
        comment="Admin username for manual runs or scheduler identifier",
    )
    status: Mapped[str] = mapped_column(
        String(20),
        default="RUNNING",
        nullable=False,
        comment="RUNNING, COMPLETED, FAILED",
    )
    overall_status: Mapped[str] = mapped_column(
        String(20),
        default="HEALTHY",
        nullable=False,
        comment="HEALTHY, WARNING, CRITICAL, ERROR",
    )
    started_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True),
        default=lambda: datetime.now(timezone.utc),
        nullable=False,
    )
    completed_at: Mapped[Optional[datetime]] = mapped_column(
        DateTime(timezone=True),
        nullable=True,
    )
    duration_seconds: Mapped[Optional[float]] = mapped_column(
        Float,
        nullable=True,
    )
    total_checks: Mapped[int] = mapped_column(Integer, default=0, nullable=False)
    passed_checks: Mapped[int] = mapped_column(Integer, default=0, nullable=False)
    warning_checks: Mapped[int] = mapped_column(Integer, default=0, nullable=False)
    critical_checks: Mapped[int] = mapped_column(Integer, default=0, nullable=False)
    total_anomalies: Mapped[int] = mapped_column(Integer, default=0, nullable=False)
    summary_json: Mapped[Optional[dict]] = mapped_column(JSON, nullable=True)
    findings_json: Mapped[Optional[list]] = mapped_column(JSON, nullable=True)
    error_message: Mapped[Optional[str]] = mapped_column(Text, nullable=True)
