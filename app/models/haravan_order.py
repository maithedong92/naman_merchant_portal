import copy
from datetime import datetime, timedelta, timezone
from typing import Any, Dict, Optional
from sqlalchemy import Boolean, DateTime, Index, JSON, Numeric, String
from sqlalchemy.dialects.postgresql import JSONB
from sqlalchemy.orm import Mapped, mapped_column

from app.core.database import Base

VN_TZ = timezone(timedelta(hours=7))


class HaravanOrder(Base):
    """
    Haravan Omnichannel Order entity persisted natively in PostgreSQL.
    Stores full Haravan order JSON (`payload`), internal fulfillment/dispatch state (`internal`),
    and indexed mirror columns for fast filtering, RBAC isolation, KPI summaries, and reporting.
    """

    __tablename__ = "haravan_orders"
    __table_args__ = (
        Index("ix_haravan_orders_store_status", "assigned_store", "order_processing_status"),
        Index("ix_haravan_orders_status_created", "order_processing_status", "haravan_created_at"),
        Index("ix_haravan_orders_created_at", "haravan_created_at"),
    )

    id: Mapped[str] = mapped_column(String(64), primary_key=True)
    order_number: Mapped[Optional[str]] = mapped_column(String(100), index=True, nullable=True)
    source: Mapped[Optional[str]] = mapped_column(String(64), index=True, nullable=True)
    assigned_store: Mapped[Optional[str]] = mapped_column(String(32), index=True, nullable=True)
    order_processing_status: Mapped[str] = mapped_column(
        String(64), index=True, nullable=False, default="Đơn hàng mới"
    )
    cancelled_status: Mapped[Optional[str]] = mapped_column(String(32), index=True, nullable=True)
    financial_status: Mapped[Optional[str]] = mapped_column(String(32), nullable=True)
    fulfillment_status: Mapped[Optional[str]] = mapped_column(String(32), nullable=True)
    total_price: Mapped[float] = mapped_column(Numeric(18, 2), nullable=False, default=0.0)
    customer_name: Mapped[Optional[str]] = mapped_column(String(255), index=True, nullable=True)
    customer_phone: Mapped[Optional[str]] = mapped_column(String(64), index=True, nullable=True)
    haravan_created_at: Mapped[Optional[datetime]] = mapped_column(
        DateTime(timezone=True), nullable=True
    )
    haravan_updated_at: Mapped[Optional[datetime]] = mapped_column(
        DateTime(timezone=True), index=True, nullable=True
    )
    completed_at: Mapped[Optional[datetime]] = mapped_column(
        DateTime(timezone=True), index=True, nullable=True
    )
    actual_total: Mapped[Optional[float]] = mapped_column(Numeric(18, 2), nullable=True)
    payload: Mapped[Dict[str, Any]] = mapped_column(
        JSON().with_variant(JSONB(), "postgresql"), nullable=False, default=dict
    )
    internal: Mapped[Dict[str, Any]] = mapped_column(
        JSON().with_variant(JSONB(), "postgresql"), nullable=False, default=dict
    )
    synced_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True),
        default=lambda: datetime.now(timezone.utc),
        nullable=False,
    )
    is_decoy: Mapped[bool] = mapped_column(
        Boolean,
        default=False,
        server_default="false",
        nullable=False,
        index=True,
    )

    @staticmethod
    def parse_iso_datetime(val: Any, assume_vn_if_naive: bool = False) -> Optional[datetime]:
        """Parse ISO strings or datetime objects into timezone-aware UTC datetimes."""
        if val is None:
            return None
        if isinstance(val, datetime):
            dt = val
        elif isinstance(val, str):
            raw = val.strip()
            if not raw:
                return None
            if raw.endswith("Z"):
                raw = raw[:-1] + "+00:00"
            try:
                dt = datetime.fromisoformat(raw)
            except ValueError:
                return None
        else:
            return None

        if dt.tzinfo is None:
            dt = dt.replace(tzinfo=VN_TZ if assume_vn_if_naive else timezone.utc)
        return dt.astimezone(timezone.utc)

    @staticmethod
    def parse_money(val: Any) -> Optional[float]:
        """Parse numeric/formatted currency value safely; return None when empty/unparseable."""
        if val is None or isinstance(val, bool):
            return None
        if isinstance(val, (int, float)):
            return float(val)
        if isinstance(val, str):
            cleaned = val.replace(",", "").strip()
            if not cleaned:
                return None
            try:
                return float(cleaned)
            except ValueError:
                return None
        try:
            return float(val)
        except (TypeError, ValueError):
            return None

    @staticmethod
    def extract_customer_name(payload: Dict[str, Any]) -> Optional[str]:
        """Extract searchable customer display name from customer / billing_address."""
        parts = []
        seen = set()
        cust = payload.get("customer") if isinstance(payload.get("customer"), dict) else {}
        fn = str(cust.get("first_name") or "").strip()
        ln = str(cust.get("last_name") or "").strip()
        full_cust = f"{fn} {ln}".strip()
        if full_cust:
            parts.append(full_cust)
            seen.add(full_cust.lower())

        bill = payload.get("billing_address") if isinstance(payload.get("billing_address"), dict) else {}
        bill_name = str(bill.get("name") or "").strip()
        if bill_name and bill_name.lower() not in seen:
            parts.append(bill_name)
            seen.add(bill_name.lower())

        ship = payload.get("shipping_address") if isinstance(payload.get("shipping_address"), dict) else {}
        ship_name = str(ship.get("name") or "").strip()
        if ship_name and ship_name.lower() not in seen:
            parts.append(ship_name)

        joined = " | ".join(parts).strip()
        return joined[:255] if joined else None

    @staticmethod
    def extract_customer_phone(payload: Dict[str, Any]) -> Optional[str]:
        """Extract searchable phone number from shipping_address / customer / billing_address."""
        ship = payload.get("shipping_address") if isinstance(payload.get("shipping_address"), dict) else {}
        cust = payload.get("customer") if isinstance(payload.get("customer"), dict) else {}
        bill = payload.get("billing_address") if isinstance(payload.get("billing_address"), dict) else {}
        for raw in (ship.get("phone"), cust.get("phone"), bill.get("phone")):
            val = str(raw or "").strip()
            if val:
                return val[:64]
        return None

    @classmethod
    def extract_mirror_fields(
        cls, payload: Dict[str, Any], internal: Optional[Dict[str, Any]] = None
    ) -> Dict[str, Any]:
        """Extract all indexed mirror column values from raw Haravan payload + internal state."""
        int_data = internal if isinstance(internal, dict) else {}
        comp_info = int_data.get("completion_info") if isinstance(int_data.get("completion_info"), dict) else {}

        raw_store = str(int_data.get("assigned_store") or "").strip()
        assigned_store = raw_store[:32] if raw_store else None

        proc_status = str(int_data.get("order_processing_status") or "").strip() or "Đơn hàng mới"
        source_val = str(payload.get("source") or payload.get("source_name") or "").strip().lower()

        total_price_val = cls.parse_money(payload.get("total_price"))
        actual_total_val: Optional[float] = None
        for cand in (comp_info.get("actual_total"), int_data.get("actual_total")):
            parsed_amt = cls.parse_money(cand)
            if parsed_amt is not None:
                actual_total_val = parsed_amt
                break

        completed_dt = (
            cls.parse_iso_datetime(int_data.get("completed_at"), assume_vn_if_naive=True)
            or cls.parse_iso_datetime(comp_info.get("completed_at"), assume_vn_if_naive=True)
        )

        order_num = str(payload.get("order_number") or payload.get("name") or "").strip()
        cancelled_st = str(payload.get("cancelled_status") or "").strip()
        financial_st = str(payload.get("financial_status") or "").strip()
        fulfillment_st = str(payload.get("fulfillment_status") or "").strip()

        return {
            "order_number": order_num[:100] if order_num else None,
            "source": source_val[:64] if source_val else None,
            "assigned_store": assigned_store,
            "order_processing_status": proc_status[:64],
            "cancelled_status": cancelled_st[:32] if cancelled_st else None,
            "financial_status": financial_st[:32] if financial_st else None,
            "fulfillment_status": fulfillment_st[:32] if fulfillment_st else None,
            "total_price": total_price_val if total_price_val is not None else 0.0,
            "customer_name": cls.extract_customer_name(payload),
            "customer_phone": cls.extract_customer_phone(payload),
            "haravan_created_at": cls.parse_iso_datetime(payload.get("created_at"), assume_vn_if_naive=False),
            "haravan_updated_at": cls.parse_iso_datetime(payload.get("updated_at"), assume_vn_if_naive=False),
            "completed_at": completed_dt,
            "actual_total": actual_total_val,
        }

    def to_dict(self) -> Dict[str, Any]:
        """Serialize back into the exact unified Haravan order shape expected by API & UI."""
        data = copy.deepcopy(self.payload) if isinstance(self.payload, dict) else {}
        data["id"] = str(self.id)
        data["internal"] = copy.deepcopy(self.internal) if isinstance(self.internal, dict) else {}
        return data
