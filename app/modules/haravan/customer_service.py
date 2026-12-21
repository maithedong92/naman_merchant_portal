import asyncio
from collections import OrderedDict
from datetime import datetime, timedelta, timezone
from decimal import Decimal, ROUND_HALF_UP
import logging
import re
import time
from typing import Any, Dict, Iterable, List, Optional, Set, Tuple
import unicodedata
import uuid

from sqlalchemy import String, Text, func, literal, or_, select
from sqlalchemy.dialects import postgresql
from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.exceptions import AppException, BadRequestError
from app.models.haravan_customer import (
    DEFAULT_QUICK_ORDER_ALLOWED_ROLES,
    HaravanCustomer,
    HaravanCustomerSyncSetting,
)
from app.models.haravan_decoy import HaravanDecoyOrder, HaravanDecoySetting
from app.models.haravan_order import HaravanOrder
from app.models.user import UserRole
from app.modules.haravan.client import HaravanClient
from app.schemas.quick_order import CONFIGURABLE_QUICK_ORDER_ROLES

logger = logging.getLogger("naman_portal.haravan.customers")

GEO_CACHE_TTL_SECONDS = 24 * 3600
GEO_STALE_RETRY_COOLDOWN_SECONDS = 120.0
GEO_COLD_ERROR_COOLDOWN_SECONDS = 25.0
GEO_EMPTY_WARDS_TTL_SECONDS = 300.0
DECOY_FLAG_CHUNK_SIZE = 40
DECOY_PHONE_CACHE_TTL_SECONDS = 30.0
MAX_CUSTOMER_ADDRESSES = 20
MAX_GEO_DISTRICTS_CACHE = 100
MAX_GEO_WARDS_CACHE = 1000
SEED_WRITE_CHUNK_SIZE = 500
MAX_INCREMENTAL_SAME_WINDOW_PAGE = 100


def _trunc(val: Optional[str], max_len: int) -> Optional[str]:
    if val is None:
        return None
    s = str(val).strip()
    if not s:
        return None
    return s[:max_len]


def _safe_int(val: Any) -> Optional[int]:
    if val is None or isinstance(val, bool):
        return None
    try:
        return int(val)
    except (TypeError, ValueError):
        return None


def _ensure_utc_dt(dt: Optional[datetime]) -> Optional[datetime]:
    """Normalize naive or aware datetime to UTC for safe comparisons."""
    if dt is None:
        return None
    if dt.tzinfo is None:
        return dt.replace(tzinfo=timezone.utc)
    return dt.astimezone(timezone.utc)


def _escape_like(text: str) -> str:
    """Escape SQL LIKE/ILIKE wildcard characters."""
    return (
        str(text)
        .replace("\\", "\\\\")
        .replace("%", "\\%")
        .replace("_", "\\_")
    )


def strip_vi_accents(text: Optional[str]) -> str:
    """Convert Vietnamese text into accent-free lowercase for fast fuzzy search."""
    if not text:
        return ""
    s = str(text).strip().replace("đ", "d").replace("Đ", "D")
    nfkd = unicodedata.normalize("NFD", s)
    cleaned = "".join(ch for ch in nfkd if unicodedata.category(ch) != "Mn")
    return re.sub(r"\s+", " ", cleaned).lower().strip()


def normalize_vn_phone(raw: Optional[str]) -> Optional[str]:
    """Normalize Vietnamese phone strings (e.g. +84 903.616.084, +840988..., 0084... -> 0903616084)."""
    if not raw:
        return None
    digits = re.sub(r"\D+", "", str(raw))
    if not digits:
        return None
    if digits.startswith("00840") and len(digits) in (14, 15):
        digits = digits[4:]
    elif digits.startswith("0084") and len(digits) in (13, 14):
        digits = "0" + digits[4:]
    elif digits.startswith("840") and len(digits) in (12, 13):
        digits = digits[2:]
    elif digits.startswith("84") and len(digits) in (11, 12):
        digits = "0" + digits[2:]
    elif digits.startswith("00") and len(digits) == 11 and digits[2] in ("3", "5", "7", "8", "9"):
        digits = digits[1:]
    elif len(digits) == 9 and digits[0] in ("3", "5", "7", "8", "9"):
        digits = "0" + digits
    if len(digits) < 8 or len(digits) > 15:
        return None
    return digits


def normalize_address_entry(raw: Optional[Dict[str, Any]]) -> Optional[Dict[str, Any]]:
    """Normalize a Haravan or UMP shipping address dict into a compact canonical shape."""
    if not isinstance(raw, dict):
        return None
    address1 = str(raw.get("address1") or "").strip()
    address2 = str(raw.get("address2") or "").strip()
    if address2 and address2.lower() not in address1.lower():
        address1 = f"{address1}, {address2}".strip(", ")
    ward = str(raw.get("ward") or "").strip()
    district = str(raw.get("district") or "").strip()
    province = str(raw.get("province") or raw.get("city") or "").strip()
    if not any((address1, ward, district, province)):
        return None
    name = str(raw.get("name") or raw.get("recipient_name") or "").strip()
    if not name:
        fn = str(raw.get("first_name") or "").strip()
        ln = str(raw.get("last_name") or "").strip()
        name = f"{ln} {fn}".strip() if (ln and fn) else (fn or ln)
    phone = normalize_vn_phone(raw.get("phone")) or str(raw.get("phone") or "").strip()
    return {
        "name": name,
        "phone": phone,
        "address1": address1,
        "ward": ward,
        "ward_code": str(raw.get("ward_code") or "").strip() or None,
        "district": district,
        "district_code": str(raw.get("district_code") or "").strip() or None,
        "province": province,
        "province_code": str(raw.get("province_code") or "").strip() or None,
        "full_address": ", ".join(p for p in (address1, ward, district, province) if p),
    }


def _address_dedup_key(addr: Dict[str, Any]) -> str:
    return "|".join(
        strip_vi_accents(addr.get(k) or "")
        for k in ("address1", "ward", "district", "province")
    )


def merge_address_lists(
    primary_list: Iterable[Optional[Dict[str, Any]]],
    secondary_list: Iterable[Optional[Dict[str, Any]]] = (),
    *,
    max_items: int = MAX_CUSTOMER_ADDRESSES,
) -> List[Dict[str, Any]]:
    """Deduplicate and preserve order of customer shipping addresses (most recent first)."""
    merged: List[Dict[str, Any]] = []
    seen: Set[str] = set()
    for raw in list(primary_list) + list(secondary_list):
        norm = normalize_address_entry(raw)
        if not norm:
            continue
        key = _address_dedup_key(norm)
        if not key.replace("|", "") or key in seen:
            continue
        seen.add(key)
        merged.append(norm)
        if len(merged) >= max_items:
            break
    return merged


def build_customer_search_text(
    *,
    full_name: str,
    phone: Optional[str],
    phone_raw: Optional[str],
    email: Optional[str],
    default_address: Optional[Dict[str, Any]],
    addresses: Optional[List[Dict[str, Any]]] = None,
) -> str:
    """
    Build combined lowercase + accent-stripped searchable text for instant local matching.
    Places ALL normalized phones (primary + default_address + ALL addresses up to MAX_CUSTOMER_ADDRESSES)
    FIRST so `[:2000]` truncation can NEVER drop any primary or secondary phone token.
    """
    parts: List[str] = []
    seen_phones: Set[str] = set()

    def _add_phone_token(raw_val: Any) -> None:
        if not raw_val:
            return
        norm = normalize_vn_phone(raw_val)
        if norm and norm not in seen_phones:
            seen_phones.add(norm)
            parts.append(norm)

    _add_phone_token(phone)
    _add_phone_token(phone_raw)
    if isinstance(default_address, dict):
        _add_phone_token(default_address.get("phone"))
    for addr in (addresses or []):
        if isinstance(addr, dict):
            _add_phone_token(addr.get("phone"))

    if phone and phone not in seen_phones:
        parts.append(phone)
    if phone_raw and phone_raw != phone and phone_raw not in seen_phones:
        parts.append(phone_raw)
    if full_name:
        parts.append(full_name)
        parts.append(strip_vi_accents(full_name))
    if email:
        parts.append(email.lower())
    if isinstance(default_address, dict):
        fa = default_address.get("full_address") or default_address.get("address1") or ""
        if fa:
            parts.append(strip_vi_accents(fa))
    return " ".join(p for p in parts if p).lower()[:2000]


def _extract_customer_full_name(doc: Dict[str, Any], fallback_addr: Optional[Dict[str, Any]] = None) -> Tuple[str, str, str]:
    fn = str(doc.get("first_name") or "").strip()
    ln = str(doc.get("last_name") or "").strip()
    if ln and fn:
        full_name = f"{ln} {fn}".strip()
    else:
        full_name = (fn or ln or "").strip()
    if not full_name and isinstance(fallback_addr, dict):
        full_name = str(fallback_addr.get("name") or "").strip()
    return fn, ln, full_name or "Khách hàng"


class HaravanCustomerService:
    """
    Manages the local Haravan + UMP customer directory:
    - Immediate seed from real historical orders (`haravan_orders WHERE is_decoy = false`).
    - Resumable background backfill from Haravan API (`GET /customers.json?since_id=...`).
    - 10-minute incremental sync (`updated_at_min` ordered `updated_at asc`).
    - Strict decoy customer filtering (`is_decoy=True` excluded from all search queries).
    - Local-only Quick Search & Quick Order upsert (ZERO outbound customer/phone push to Haravan API).
    - 24h single-flight bounded LRU cached Vietnam Provinces/Districts/Wards lookup from Haravan Geo API.
    """

    def __init__(self, client: Optional[HaravanClient] = None):
        self.client = client or HaravanClient()
        self._geo_provinces_cache: Optional[Tuple[float, List[Dict[str, Any]]]] = None
        self._geo_districts_cache: "OrderedDict[int, Tuple[float, List[Dict[str, Any]]]]" = OrderedDict()
        self._geo_wards_cache: "OrderedDict[int, Tuple[float, List[Dict[str, Any]]]]" = OrderedDict()
        self._geo_provinces_err_until: float = 0.0
        self._geo_districts_err_until: Dict[int, float] = {}
        self._geo_wards_err_until: Dict[int, float] = {}
        self._geo_provinces_lock: Optional[asyncio.Lock] = None
        self._geo_district_locks: Dict[int, asyncio.Lock] = {}
        self._geo_ward_locks: Dict[int, asyncio.Lock] = {}
        self._decoy_phone_cache: Optional[Tuple[float, Set[str]]] = None
        self._decoy_phone_cache_lock: Optional[asyncio.Lock] = None

    def invalidate_decoy_phone_cache(self) -> None:
        self._decoy_phone_cache = None

    def _get_decoy_phone_lock(self) -> asyncio.Lock:
        if self._decoy_phone_cache_lock is None:
            self._decoy_phone_cache_lock = asyncio.Lock()
        return self._decoy_phone_cache_lock

    def _get_provinces_lock(self) -> asyncio.Lock:
        if self._geo_provinces_lock is None:
            self._geo_provinces_lock = asyncio.Lock()
        return self._geo_provinces_lock

    @staticmethod
    def _get_keyed_lock(locks: Dict[int, asyncio.Lock], key: int, max_locks: int = 500) -> asyncio.Lock:
        if len(locks) > max_locks:
            for k in [k for k, lk in list(locks.items()) if not lk.locked()][: max_locks // 2]:
                locks.pop(k, None)
        lk = locks.get(key)
        if lk is None:
            lk = asyncio.Lock()
            locks[key] = lk
        return lk

    async def close(self) -> None:
        await self.client.close()

    async def get_or_create_settings(self, db: AsyncSession) -> HaravanCustomerSyncSetting:
        setting = (
            await db.execute(
                select(HaravanCustomerSyncSetting).where(HaravanCustomerSyncSetting.id == "default")
            )
        ).scalar_one_or_none()
        if setting is not None:
            return setting

        had_pending = bool(db.new or db.dirty or db.deleted)
        new_setting = HaravanCustomerSyncSetting(
            id="default",
            sync_enabled=True,
            backfill_completed=False,
            backfill_synced_count=0,
            quick_order_allowed_roles=list(DEFAULT_QUICK_ORDER_ALLOWED_ROLES),
        )
        try:
            async with db.begin_nested():
                db.add(new_setting)
                await db.flush()
            setting = new_setting
            if not had_pending:
                await db.commit()
                await db.refresh(setting)
            return setting
        except IntegrityError:
            existing = (
                await db.execute(
                    select(HaravanCustomerSyncSetting).where(HaravanCustomerSyncSetting.id == "default")
                )
            ).scalar_one_or_none()
            if existing is not None:
                return existing
            raise

    async def _load_owned_decoy_phone_pool(self, db: AsyncSession) -> Set[str]:
        decoy_phones: Set[str] = set()
        decoy_setting = (
            await db.execute(
                select(HaravanDecoySetting.owned_phone_pool).where(HaravanDecoySetting.id == "default")
            )
        ).scalar_one_or_none()
        if isinstance(decoy_setting, list):
            for raw_p in decoy_setting:
                norm_p = normalize_vn_phone(raw_p)
                if norm_p:
                    decoy_phones.add(norm_p)
        return decoy_phones

    async def _load_decoy_phones_uncached(self, db: AsyncSession) -> Set[str]:
        decoy_phones = await self._load_owned_decoy_phone_pool(db)

        phone_rows = (
            await db.execute(
                select(HaravanDecoyOrder.customer_phone)
                .where(HaravanDecoyOrder.customer_phone.is_not(None))
                .distinct()
            )
        ).scalars().all()
        for phone in phone_rows:
            norm_p = normalize_vn_phone(phone)
            if norm_p:
                decoy_phones.add(norm_p)

        order_decoy_phones = (
            await db.execute(
                select(HaravanOrder.customer_phone)
                .where(
                    HaravanOrder.is_decoy.is_(True),
                    HaravanOrder.customer_phone.is_not(None),
                )
                .distinct()
            )
        ).scalars().all()
        for phone in order_decoy_phones:
            norm_p = normalize_vn_phone(phone)
            if norm_p:
                decoy_phones.add(norm_p)
        return decoy_phones

    async def _load_decoy_sets(
        self,
        db: AsyncSession,
        *,
        candidate_order_ids: Optional[Iterable[str]] = None,
        use_phone_cache: bool = False,
    ) -> Tuple[Set[str], Set[str]]:
        """Load decoy phone pool and relevant decoy Haravan order IDs to guarantee zero decoy leakage."""
        is_pg = (
            getattr(getattr(getattr(db, "bind", None), "dialect", None), "name", None)
            == "postgresql"
        )
        if use_phone_cache and is_pg:
            now_ts = time.monotonic()
            cached = self._decoy_phone_cache
            if cached is not None and (now_ts - cached[0]) < DECOY_PHONE_CACHE_TTL_SECONDS:
                decoy_phones = set(cached[1])
            else:
                async with self._get_decoy_phone_lock():
                    now_ts = time.monotonic()
                    cached = self._decoy_phone_cache
                    if cached is not None and (now_ts - cached[0]) < DECOY_PHONE_CACHE_TTL_SECONDS:
                        decoy_phones = set(cached[1])
                    else:
                        loaded = await self._load_decoy_phones_uncached(db)
                        self._decoy_phone_cache = (time.monotonic(), set(loaded))
                        decoy_phones = loaded
        else:
            decoy_phones = await self._load_decoy_phones_uncached(db)

        decoy_order_ids: Set[str] = set()
        if candidate_order_ids is not None:
            clean_candidates = [str(x).strip() for x in candidate_order_ids if str(x or "").strip()]
            if clean_candidates:
                matched_decoy_oids = (
                    await db.execute(
                        select(HaravanDecoyOrder.haravan_order_id).where(
                            HaravanDecoyOrder.haravan_order_id.in_(clean_candidates)
                        )
                    )
                ).scalars().all()
                for oid in matched_decoy_oids:
                    if oid:
                        decoy_order_ids.add(str(oid).strip())
                matched_hrv_decoy_oids = (
                    await db.execute(
                        select(HaravanOrder.id).where(
                            HaravanOrder.is_decoy.is_(True),
                            HaravanOrder.id.in_(clean_candidates),
                        )
                    )
                ).scalars().all()
                for oid in matched_hrv_decoy_oids:
                    if oid:
                        decoy_order_ids.add(str(oid).strip())
        else:
            decoy_oid_rows = (
                await db.execute(
                    select(HaravanDecoyOrder.haravan_order_id)
                    .where(HaravanDecoyOrder.haravan_order_id.is_not(None))
                    .distinct()
                )
            ).scalars().all()
            for oid in decoy_oid_rows:
                if oid:
                    decoy_order_ids.add(str(oid).strip())
            hrv_decoy_oid_rows = (
                await db.execute(
                    select(HaravanOrder.id).where(HaravanOrder.is_decoy.is_(True))
                )
            ).scalars().all()
            for oid in hrv_decoy_oid_rows:
                if oid:
                    decoy_order_ids.add(str(oid).strip())

        return decoy_phones, decoy_order_ids

    async def flag_decoy_customers_by_phones(
        self,
        db: AsyncSession,
        raw_phones: Iterable[Any],
    ) -> int:
        """
        Retroactively flag existing haravan_customers matching newly added decoy phones
        across BOTH primary `phone` AND secondary `default_address`/`addresses[*].phone`.
        Chunked in bounded batches (and uses PostgreSQL `ILIKE ANY(ARRAY[...])`) to avoid
        query-plan explosion and statement_timeout on large decoy phone pools.
        """
        norm_phones = sorted({p for raw in raw_phones if (p := normalize_vn_phone(raw))})
        if not norm_phones:
            return 0
        norm_set = set(norm_phones)
        is_pg = (
            getattr(getattr(getattr(db, "bind", None), "dialect", None), "name", None)
            == "postgresql"
        )
        flagged = 0
        seen_row_ids: Set[str] = set()
        for start_idx in range(0, len(norm_phones), DECOY_FLAG_CHUNK_SIZE):
            chunk = norm_phones[start_idx : start_idx + DECOY_FLAG_CHUNK_SIZE]
            if is_pg:
                patterns = [f"%{_escape_like(p)}%" for p in chunk]
                match_cond = or_(
                    HaravanCustomer.phone == func.any_(literal(chunk, type_=postgresql.ARRAY(String))),
                    HaravanCustomer.search_text.op("ILIKE")(
                        func.any_(literal(patterns, type_=postgresql.ARRAY(Text)))
                    ),
                )
            else:
                match_clauses = [HaravanCustomer.phone.in_(chunk)]
                for p in chunk:
                    match_clauses.append(
                        HaravanCustomer.search_text.ilike(f"%{_escape_like(p)}%", escape="\\")
                    )
                match_cond = or_(*match_clauses)
            candidates = (
                await db.execute(
                    select(HaravanCustomer).where(
                        HaravanCustomer.is_decoy == False,  # noqa: E712
                        match_cond,
                    )
                )
            ).scalars().all()
            for row in candidates:
                if row.id in seen_row_ids or row.is_decoy:
                    continue
                seen_row_ids.add(row.id)
                row_phones = self._collect_customer_doc_phones(
                    {
                        "phone": row.phone,
                        "default_address": row.default_address,
                        "addresses": row.addresses,
                    },
                    row.phone,
                    row.addresses,
                )
                if row_phones.intersection(norm_set):
                    row.is_decoy = True
                    flagged += 1
        if flagged > 0:
            self.invalidate_decoy_phone_cache()
        return flagged

    @staticmethod
    def _collect_customer_doc_phones(
        cust_doc: Dict[str, Any],
        norm_phone: Optional[str],
        addresses: Optional[Iterable[Dict[str, Any]]] = None,
    ) -> Set[str]:
        phones: Set[str] = set()
        if norm_phone:
            phones.add(norm_phone)
        raw_top = normalize_vn_phone(cust_doc.get("phone"))
        if raw_top:
            phones.add(raw_top)
        def_addr = cust_doc.get("default_address")
        if isinstance(def_addr, dict):
            dp = normalize_vn_phone(def_addr.get("phone"))
            if dp:
                phones.add(dp)
        raw_addrs = cust_doc.get("addresses")
        if isinstance(raw_addrs, list):
            for addr in raw_addrs:
                if isinstance(addr, dict):
                    ap = normalize_vn_phone(addr.get("phone"))
                    if ap:
                        phones.add(ap)
        if addresses:
            for addr in addresses:
                if isinstance(addr, dict):
                    ap = normalize_vn_phone(addr.get("phone"))
                    if ap:
                        phones.add(ap)
        return phones

    @classmethod
    def _is_decoy_customer_doc(
        cls,
        cust_doc: Dict[str, Any],
        norm_phone: Optional[str],
        decoy_phones: Set[str],
        decoy_order_ids: Set[str],
        addresses: Optional[Iterable[Dict[str, Any]]] = None,
    ) -> bool:
        all_phones = cls._collect_customer_doc_phones(cust_doc, norm_phone, addresses)
        if all_phones.intersection(decoy_phones):
            return True
        last_oid = str(cust_doc.get("last_order_id") or "").strip()
        if last_oid and last_oid in decoy_order_ids:
            return True
        return False

    async def _upsert_haravan_api_customers_batch(
        self,
        db: AsyncSession,
        customers: List[Dict[str, Any]],
        decoy_phones: Set[str],
        decoy_order_ids: Set[str],
    ) -> Tuple[int, int, int]:
        """Upsert a batch of Haravan API customer docs. Returns (upserted_real, skipped_decoy, total)."""
        if not customers:
            return 0, 0, 0

        now_utc = datetime.now(timezone.utc)
        hrv_ids: List[str] = []
        phones_to_lookup: Set[str] = set()
        parsed_entries: List[Dict[str, Any]] = []

        for raw in customers:
            if not isinstance(raw, dict) or raw.get("id") is None:
                continue
            hrv_id = str(raw["id"]).strip()
            if not hrv_id:
                continue
            hrv_ids.append(hrv_id)

            default_addr = normalize_address_entry(raw.get("default_address"))
            raw_addrs = raw.get("addresses") if isinstance(raw.get("addresses"), list) else []
            merged_addrs = merge_address_lists(
                [default_addr] if default_addr else [],
                raw_addrs,
            )
            if default_addr is None and merged_addrs:
                default_addr = merged_addrs[0]

            raw_phone = str(raw.get("phone") or (default_addr.get("phone") if default_addr else "") or "").strip()
            norm_phone = normalize_vn_phone(raw_phone)
            all_doc_phones = self._collect_customer_doc_phones(raw, norm_phone, merged_addrs)
            phones_to_lookup.update(all_doc_phones)

            fn, ln, full_name = _extract_customer_full_name(raw, default_addr)
            email = str(raw.get("email") or "").strip().lower() or None
            is_decoy = self._is_decoy_customer_doc(
                raw, norm_phone, decoy_phones, decoy_order_ids, addresses=merged_addrs
            )

            try:
                orders_count = int(raw.get("orders_count") or 0)
            except (TypeError, ValueError):
                orders_count = 0
            total_spent = HaravanOrder.parse_money(raw.get("total_spent")) or 0.0
            last_order_id = str(raw.get("last_order_id") or "").strip() or None
            last_order_name = str(raw.get("last_order_name") or "").strip() or None
            last_order_at = _ensure_utc_dt(HaravanOrder.parse_iso_datetime(raw.get("last_order_date")))
            hrv_updated_at = _ensure_utc_dt(HaravanOrder.parse_iso_datetime(raw.get("updated_at")))

            parsed_entries.append(
                {
                    "hrv_id": _trunc(hrv_id, 64) or hrv_id[:64],
                    "row_id": _trunc(f"hrv-{hrv_id}", 80) or f"hrv-{hrv_id}"[:80],
                    "phone": _trunc(norm_phone, 32),
                    "phone_raw": _trunc(raw_phone, 64),
                    "email": _trunc(email, 255),
                    "first_name": _trunc(fn, 120),
                    "last_name": _trunc(ln, 120),
                    "full_name": _trunc(full_name, 255) or "Khách hàng",
                    "default_address": default_addr,
                    "addresses": merged_addrs,
                    "orders_count": orders_count,
                    "total_spent": total_spent,
                    "last_order_id": _trunc(last_order_id, 64),
                    "last_order_name": _trunc(last_order_name, 100),
                    "last_order_at": last_order_at,
                    "note": str(raw.get("note") or "").strip() or None,
                    "tags": str(raw.get("tags") or "").strip() or None,
                    "group_name": _trunc(raw.get("group_name"), 120),
                    "is_decoy": is_decoy,
                    "all_phones": all_doc_phones,
                    "haravan_updated_at": hrv_updated_at,
                }
            )

        if not parsed_entries:
            return 0, 0, 0

        existing_by_hrv: Dict[str, HaravanCustomer] = {}
        existing_rows = (
            await db.execute(
                select(HaravanCustomer).where(HaravanCustomer.haravan_customer_id.in_(hrv_ids))
            )
        ).scalars().all()
        existing_decoy_phones: Set[str] = set()
        for r in existing_rows:
            if r.haravan_customer_id:
                existing_by_hrv[r.haravan_customer_id] = r
            if r.is_decoy:
                existing_decoy_phones.update(
                    self._collect_customer_doc_phones(
                        {"phone": r.phone, "default_address": r.default_address, "addresses": r.addresses},
                        r.phone,
                        r.addresses,
                    )
                )

        existing_seeds_by_phone: Dict[str, List[HaravanCustomer]] = {}
        if phones_to_lookup:
            phone_list = list(phones_to_lookup)
            seed_rows = (
                await db.execute(
                    select(HaravanCustomer).where(
                        HaravanCustomer.haravan_customer_id.is_(None),
                        HaravanCustomer.phone.in_(phone_list),
                    )
                )
            ).scalars().all()
            for r in seed_rows:
                if r.phone:
                    existing_seeds_by_phone.setdefault(r.phone, []).append(r)
                if r.is_decoy:
                    existing_decoy_phones.update(
                        self._collect_customer_doc_phones(
                            {"phone": r.phone, "default_address": r.default_address, "addresses": r.addresses},
                            r.phone,
                            r.addresses,
                        )
                    )

            # Sticky decoy persistence: check ANY existing is_decoy=True row (seed-*, ump-*, or hrv-*)
            # sharing any phone in this batch so rotated decoy phones can NEVER resurrect as new hrv-* rows.
            decoy_phone_rows = (
                await db.execute(
                    select(HaravanCustomer).where(
                        HaravanCustomer.is_decoy == True,  # noqa: E712
                        HaravanCustomer.phone.in_(phone_list),
                    )
                )
            ).scalars().all()
            for dr in decoy_phone_rows:
                existing_decoy_phones.update(
                    self._collect_customer_doc_phones(
                        {"phone": dr.phone, "default_address": dr.default_address, "addresses": dr.addresses},
                        dr.phone,
                        dr.addresses,
                    )
                )

        upserted_real = 0
        decoy_cnt = 0
        seen_in_batch: Set[str] = set()
        decoy_phones_to_propagate: Set[str] = set()

        def _apply_update(row: HaravanCustomer, ent: Dict[str, Any]) -> None:
            merged_addrs = merge_address_lists(ent["addresses"], row.addresses or [])
            def_addr = ent["default_address"] or row.default_address or (merged_addrs[0] if merged_addrs else None)
            row.phone = _trunc(ent["phone"] or row.phone, 32)
            row.phone_raw = _trunc(ent["phone_raw"] or row.phone_raw, 64)
            row.email = _trunc(ent["email"] or row.email, 255)
            row.first_name = _trunc(ent["first_name"] or row.first_name, 120)
            row.last_name = _trunc(ent["last_name"] or row.last_name, 120)
            if ent["full_name"] and ent["full_name"] != "Khách hàng":
                row.full_name = _trunc(ent["full_name"], 255) or row.full_name
            row.default_address = def_addr
            row.addresses = merged_addrs
            row.orders_count = max(int(row.orders_count or 0), int(ent["orders_count"] or 0))
            row.total_spent = max(float(row.total_spent or 0.0), float(ent["total_spent"] or 0.0))
            if ent["last_order_id"]:
                row.last_order_id = _trunc(ent["last_order_id"], 64)
            if ent["last_order_name"]:
                row.last_order_name = _trunc(ent["last_order_name"], 100)
            row_last_at = _ensure_utc_dt(row.last_order_at)
            ent_last_at = _ensure_utc_dt(ent["last_order_at"])
            if ent_last_at and (row_last_at is None or ent_last_at > row_last_at):
                row.last_order_at = ent_last_at
            if ent["note"]:
                row.note = ent["note"]
            if ent["tags"]:
                row.tags = ent["tags"]
            if ent["group_name"]:
                row.group_name = _trunc(ent["group_name"], 120)
            # Strict decoy persistence: once identified as decoy, never un-flag
            if ent["is_decoy"]:
                row.is_decoy = True
            row.source = "HARAVAN_API"
            row.haravan_updated_at = ent["haravan_updated_at"] or row.haravan_updated_at
            row.synced_at = now_utc
            row.search_text = build_customer_search_text(
                full_name=row.full_name,
                phone=row.phone,
                phone_raw=row.phone_raw,
                email=row.email,
                default_address=row.default_address,
                addresses=row.addresses,
            )

        for ent in parsed_entries:
            hid = ent["hrv_id"]
            if hid in seen_in_batch:
                continue
            seen_in_batch.add(hid)

            # Sticky decoy persistence: if ANY existing row (hrv-*, seed-*, ump-*) sharing any phone
            # of this customer is already flagged decoy, keep this entry flagged decoy too.
            if not ent["is_decoy"] and ent["all_phones"].intersection(existing_decoy_phones):
                ent["is_decoy"] = True

            # If Haravan API identifies this customer as a decoy, collect ALL its phones to flag
            # sibling HARAVAN_API, seed-*, and ump-* rows across primary & secondary addresses.
            if ent["is_decoy"]:
                decoy_phones_to_propagate.update(ent["all_phones"])
                existing_decoy_phones.update(ent["all_phones"])
                for dp in ent["all_phones"]:
                    for seed_r in existing_seeds_by_phone.get(dp, []):
                        seed_r.is_decoy = True

            row = existing_by_hrv.get(hid)
            if row is None and ent["phone"] and ent["phone"] in existing_seeds_by_phone and not ent["is_decoy"]:
                seed_list = existing_seeds_by_phone[ent["phone"]]
                non_decoy_idx = next((i for i, sr in enumerate(seed_list) if not sr.is_decoy), None)
                if non_decoy_idx is not None:
                    candidate_seed = seed_list.pop(non_decoy_idx)
                    try:
                        async with db.begin_nested():
                            candidate_seed.haravan_customer_id = hid
                            await db.flush()
                        row = candidate_seed
                        existing_by_hrv[hid] = candidate_seed
                    except IntegrityError:
                        # Concurrent insert already claimed haravan_customer_id — fetch winner cleanly
                        row = (
                            await db.execute(
                                select(HaravanCustomer).where(HaravanCustomer.haravan_customer_id == hid)
                            )
                        ).scalar_one_or_none()
                        if row is not None:
                            existing_by_hrv[hid] = row

            if row is None:
                merged_addrs = ent["addresses"]
                search_text = build_customer_search_text(
                    full_name=ent["full_name"],
                    phone=ent["phone"],
                    phone_raw=ent["phone_raw"],
                    email=ent["email"],
                    default_address=ent["default_address"],
                    addresses=merged_addrs,
                )
                new_row = HaravanCustomer(
                    id=ent["row_id"],
                    haravan_customer_id=hid,
                    phone=ent["phone"],
                    phone_raw=ent["phone_raw"],
                    email=ent["email"],
                    first_name=ent["first_name"],
                    last_name=ent["last_name"],
                    full_name=ent["full_name"],
                    search_text=search_text,
                    default_address=ent["default_address"],
                    addresses=merged_addrs,
                    orders_count=ent["orders_count"],
                    total_spent=ent["total_spent"],
                    last_order_id=ent["last_order_id"],
                    last_order_name=ent["last_order_name"],
                    last_order_at=ent["last_order_at"],
                    note=ent["note"],
                    tags=ent["tags"],
                    group_name=ent["group_name"],
                    source="HARAVAN_API",
                    is_decoy=ent["is_decoy"],
                    haravan_updated_at=ent["haravan_updated_at"],
                    synced_at=now_utc,
                )
                try:
                    async with db.begin_nested():
                        db.add(new_row)
                        await db.flush()
                    existing_by_hrv[hid] = new_row
                except IntegrityError:
                    # Concurrent insert won the race — re-fetch and update cleanly
                    existing_row = (
                        await db.execute(
                            select(HaravanCustomer).where(
                                or_(
                                    HaravanCustomer.haravan_customer_id == hid,
                                    HaravanCustomer.id == ent["row_id"],
                                )
                            )
                        )
                    ).scalar_one_or_none()
                    if existing_row is not None:
                        _apply_update(existing_row, ent)
                        existing_by_hrv[hid] = existing_row
            else:
                _apply_update(row, ent)

            if ent["is_decoy"]:
                decoy_cnt += 1
            else:
                upserted_real += 1

        if decoy_phones_to_propagate:
            await self.flag_decoy_customers_by_phones(db, decoy_phones_to_propagate)

        await db.commit()
        return upserted_real, decoy_cnt, len(seen_in_batch)

    async def seed_customers_from_local_orders(self, db: AsyncSession, batch_size: int = 2000) -> Dict[str, Any]:
        """
        Immediately build customer directory from real historical Haravan orders
        (`haravan_orders WHERE is_decoy = false AND id NOT LIKE 'ump-%'`)
        using keyset pagination (`id > last_id`) and chunked customer lookups so 60k+ orders
        seed safely without OOM or PostgreSQL statement_timeout.
        """
        decoy_phones, decoy_order_ids = await self._load_decoy_sets(db)
        aggregated: Dict[str, Dict[str, Any]] = {}
        last_seen_id: Optional[str] = None
        scanned_orders = 0

        is_pg = (
            getattr(getattr(getattr(db, "bind", None), "dialect", None), "name", None)
            == "postgresql"
        )

        while True:
            if is_pg:
                stmt = select(
                    HaravanOrder.id,
                    HaravanOrder.order_number,
                    HaravanOrder.customer_name,
                    HaravanOrder.customer_phone,
                    HaravanOrder.total_price,
                    HaravanOrder.haravan_created_at,
                    HaravanOrder.payload["customer"].label("cust_json"),
                    HaravanOrder.payload["shipping_address"].label("ship_json"),
                    HaravanOrder.payload["billing_address"].label("bill_json"),
                    HaravanOrder.payload["email"].label("pl_email"),
                )
            else:
                stmt = select(
                    HaravanOrder.id,
                    HaravanOrder.order_number,
                    HaravanOrder.customer_name,
                    HaravanOrder.customer_phone,
                    HaravanOrder.total_price,
                    HaravanOrder.haravan_created_at,
                    HaravanOrder.payload,
                )

            stmt = stmt.where(
                HaravanOrder.is_decoy.is_(False),
                ~HaravanOrder.id.like("ump-%"),
            )
            if last_seen_id is not None:
                stmt = stmt.where(HaravanOrder.id > last_seen_id)
            stmt = stmt.order_by(HaravanOrder.id.asc()).limit(batch_size)

            rows = (await db.execute(stmt)).all()
            if not rows:
                break
            scanned_orders += len(rows)
            last_seen_id = str(rows[-1][0])

            for row_tuple in rows:
                if is_pg:
                    (
                        oid,
                        order_number,
                        cust_name,
                        cust_phone,
                        total_price,
                        created_at,
                        cust_raw,
                        ship_raw,
                        bill_raw,
                        pl_email,
                    ) = row_tuple
                    cust_obj = cust_raw if isinstance(cust_raw, dict) else {}
                    raw_ship_dict = ship_raw if isinstance(ship_raw, dict) else {}
                    raw_bill_dict = bill_raw if isinstance(bill_raw, dict) else {}
                    ship_addr = normalize_address_entry(raw_ship_dict)
                    bill_addr = normalize_address_entry(raw_bill_dict)
                else:
                    oid, order_number, cust_name, cust_phone, total_price, created_at, payload = row_tuple
                    pl = payload if isinstance(payload, dict) else {}
                    cust_obj = pl.get("customer") if isinstance(pl.get("customer"), dict) else {}
                    raw_ship_dict = pl.get("shipping_address") if isinstance(pl.get("shipping_address"), dict) else {}
                    raw_bill_dict = pl.get("billing_address") if isinstance(pl.get("billing_address"), dict) else {}
                    ship_addr = normalize_address_entry(raw_ship_dict)
                    bill_addr = normalize_address_entry(raw_bill_dict)
                    pl_email = pl.get("email")

                if str(oid) in decoy_order_ids:
                    continue
                best_addr = ship_addr or bill_addr

                # Check ALL phones on this order (including phone-only raw address dicts and customer addresses)
                order_phones: Set[str] = self._collect_customer_doc_phones(cust_obj, None)
                for cand_p in (
                    raw_ship_dict.get("phone"),
                    raw_bill_dict.get("phone"),
                    ship_addr.get("phone") if ship_addr else None,
                    bill_addr.get("phone") if bill_addr else None,
                    cust_phone,
                ):
                    np = normalize_vn_phone(cand_p)
                    if np:
                        order_phones.add(np)
                if order_phones.intersection(decoy_phones):
                    continue

                raw_phone = (
                    cust_obj.get("phone")
                    or (best_addr.get("phone") if best_addr else None)
                    or cust_phone
                )
                norm_phone = normalize_vn_phone(raw_phone)

                # Only treat genuine numeric Haravan IDs as haravan_customer_id
                raw_cid = str(cust_obj.get("id") or "").strip()
                hrv_cid = raw_cid if raw_cid.isdigit() else None
                if not hrv_cid and not norm_phone:
                    continue

                agg_key = f"cid:{hrv_cid}" if hrv_cid else f"ph:{norm_phone}"
                fn, ln, parsed_name = _extract_customer_full_name(cust_obj, best_addr)
                if parsed_name == "Khách hàng" and cust_name:
                    parsed_name = str(cust_name).strip()
                email = str(cust_obj.get("email") or pl_email or "").strip().lower() or None
                price_val = float(total_price or 0.0)
                created_utc = _ensure_utc_dt(created_at)

                ent = aggregated.get(agg_key)
                if ent is None:
                    aggregated[agg_key] = {
                        "haravan_customer_id": _trunc(hrv_cid, 64),
                        "phone": _trunc(norm_phone, 32),
                        "phone_raw": _trunc(raw_phone, 64),
                        "email": _trunc(email, 255),
                        "first_name": _trunc(fn, 120),
                        "last_name": _trunc(ln, 120),
                        "full_name": _trunc(parsed_name, 255) or "Khách hàng",
                        "addresses": [a for a in (ship_addr, bill_addr) if a],
                        "orders_count": 1,
                        "total_spent": price_val,
                        "last_order_id": _trunc(str(oid), 64),
                        "last_order_name": _trunc(order_number, 100),
                        "last_order_at": created_utc,
                    }
                else:
                    ent["orders_count"] += 1
                    ent["total_spent"] += price_val
                    ent_last_at = _ensure_utc_dt(ent["last_order_at"])
                    if created_utc and (ent_last_at is None or created_utc > ent_last_at):
                        ent["last_order_at"] = created_utc
                        ent["last_order_name"] = order_number
                        ent["last_order_id"] = str(oid)
                        if ship_addr:
                            ent["addresses"].insert(0, ship_addr)
                        elif bill_addr:
                            ent["addresses"].insert(0, bill_addr)
                    elif ship_addr and len(ent["addresses"]) < MAX_CUSTOMER_ADDRESSES:
                        ent["addresses"].append(ship_addr)
                    elif bill_addr and len(ent["addresses"]) < MAX_CUSTOMER_ADDRESSES:
                        ent["addresses"].append(bill_addr)
                    if not ent["phone"] and norm_phone:
                        ent["phone"] = norm_phone
                        ent["phone_raw"] = str(raw_phone or "").strip() or None
                    if not ent["email"] and email:
                        ent["email"] = email
                    if ent["full_name"] == "Khách hàng" and parsed_name != "Khách hàng":
                        ent["full_name"] = parsed_name

        # Merge entries sharing the same phone when one had hrv_cid and another did not
        by_phone_cid: Dict[str, str] = {}
        for k, v in list(aggregated.items()):
            if k.startswith("cid:") and v["phone"]:
                by_phone_cid[v["phone"]] = k
        for k in [k for k in list(aggregated.keys()) if k.startswith("ph:")]:
            v = aggregated[k]
            target_k = by_phone_cid.get(v["phone"] or "")
            if target_k and target_k in aggregated:
                t = aggregated[target_k]
                t["orders_count"] += v["orders_count"]
                t["total_spent"] += v["total_spent"]
                v_at = _ensure_utc_dt(v["last_order_at"])
                t_at = _ensure_utc_dt(t["last_order_at"])
                if v_at and (t_at is None or v_at > t_at):
                    t["last_order_at"] = v_at
                    t["last_order_name"] = v["last_order_name"]
                    t["last_order_id"] = v["last_order_id"]
                    t["addresses"] = v["addresses"] + t["addresses"]
                else:
                    t["addresses"].extend(v["addresses"])
                aggregated.pop(k, None)

        now_utc = datetime.now(timezone.utc)
        all_entries = list(aggregated.values())
        created_cnt = 0
        updated_cnt = 0

        for start_idx in range(0, len(all_entries), SEED_WRITE_CHUNK_SIZE):
            chunk = all_entries[start_idx : start_idx + SEED_WRITE_CHUNK_SIZE]
            chunk_cids = [e["haravan_customer_id"] for e in chunk if e["haravan_customer_id"]]
            chunk_row_ids = [
                f"hrv-{e['haravan_customer_id']}" if e["haravan_customer_id"] else f"seed-{e['phone']}"
                for e in chunk
            ]
            chunk_phones = [e["phone"] for e in chunk if e["phone"]]

            lookup_clauses = [HaravanCustomer.id.in_(chunk_row_ids)]
            if chunk_cids:
                lookup_clauses.append(HaravanCustomer.haravan_customer_id.in_(chunk_cids))
            if chunk_phones:
                lookup_clauses.append(
                    HaravanCustomer.phone.in_(chunk_phones)
                )

            existing_chunk = (
                await db.execute(select(HaravanCustomer).where(or_(*lookup_clauses)))
            ).scalars().all()
            # Deterministic ordering: non-decoy highest-orders rows first so duplicate-phone maps never depend on heap order
            sorted_existing = sorted(
                existing_chunk,
                key=lambda r: (bool(r.is_decoy), -(int(r.orders_count or 0)), str(r.id)),
            )
            decoy_phones_in_chunk = {r.phone for r in existing_chunk if r.is_decoy and r.phone}
            by_hrv_id = {r.haravan_customer_id: r for r in sorted_existing if r.haravan_customer_id}
            by_id = {r.id: r for r in sorted_existing}
            by_unlinked_phone: Dict[str, HaravanCustomer] = {}
            by_any_phone: Dict[str, HaravanCustomer] = {}
            for r in sorted_existing:
                if r.phone:
                    if not r.haravan_customer_id and r.phone not in by_unlinked_phone:
                        by_unlinked_phone[r.phone] = r
                    if r.phone not in by_any_phone:
                        by_any_phone[r.phone] = r

            for ent in chunk:
                cid = ent["haravan_customer_id"]
                ph = ent["phone"]
                raw_row_id = f"hrv-{cid}" if cid else f"seed-{ph}"
                row_id = _trunc(raw_row_id, 80) or raw_row_id[:80]
                if ph and ph in decoy_phones_in_chunk:
                    continue
                if cid:
                    # Never match onto a row that already belongs to a DIFFERENT haravan_customer_id
                    row = by_hrv_id.get(cid) or by_id.get(row_id) or (by_unlinked_phone.get(ph) if ph else None)
                else:
                    row = by_id.get(row_id) or (by_any_phone.get(ph) if ph else None)

                addrs = merge_address_lists(ent["addresses"])
                def_addr = addrs[0] if addrs else None

                async def _merge_seed_into_row(target_row: HaravanCustomer) -> bool:
                    # Never un-flag an existing decoy customer record
                    if target_row.is_decoy:
                        return False
                    if cid and not target_row.haravan_customer_id:
                        trunc_cid = _trunc(cid, 64)
                        try:
                            async with db.begin_nested():
                                target_row.haravan_customer_id = trunc_cid
                                await db.flush()
                            by_hrv_id[cid] = target_row
                            if ph:
                                by_unlinked_phone.pop(ph, None)
                        except IntegrityError:
                            winner = (
                                await db.execute(
                                    select(HaravanCustomer).where(
                                        HaravanCustomer.haravan_customer_id == trunc_cid
                                    )
                                )
                            ).scalar_one_or_none()
                            if winner is None or winner.is_decoy:
                                return False
                            by_hrv_id[cid] = winner
                            target_row = winner
                    merged = merge_address_lists(target_row.addresses or [], addrs)
                    target_row.addresses = merged
                    if not target_row.default_address and def_addr:
                        target_row.default_address = def_addr
                    target_row.orders_count = max(int(target_row.orders_count or 0), int(ent["orders_count"]))
                    target_row.total_spent = max(float(target_row.total_spent or 0.0), float(ent["total_spent"]))
                    row_last_at = _ensure_utc_dt(target_row.last_order_at)
                    ent_last_at = _ensure_utc_dt(ent["last_order_at"])
                    if ent_last_at and (row_last_at is None or ent_last_at > row_last_at):
                        target_row.last_order_at = ent_last_at
                        target_row.last_order_name = _trunc(ent["last_order_name"], 100)
                        target_row.last_order_id = _trunc(ent["last_order_id"], 64)
                    target_row.search_text = build_customer_search_text(
                        full_name=target_row.full_name,
                        phone=target_row.phone,
                        phone_raw=target_row.phone_raw,
                        email=target_row.email,
                        default_address=target_row.default_address,
                        addresses=target_row.addresses,
                    )
                    return True

                if row is None:
                    new_row = HaravanCustomer(
                        id=row_id,
                        haravan_customer_id=_trunc(cid, 64),
                        phone=_trunc(ph, 32),
                        phone_raw=_trunc(ent["phone_raw"], 64),
                        email=_trunc(ent["email"], 255),
                        first_name=_trunc(ent["first_name"], 120),
                        last_name=_trunc(ent["last_name"], 120),
                        full_name=_trunc(ent["full_name"], 255) or "Khách hàng",
                        search_text=build_customer_search_text(
                            full_name=ent["full_name"],
                            phone=ph,
                            phone_raw=ent["phone_raw"],
                            email=ent["email"],
                            default_address=def_addr,
                            addresses=addrs,
                        ),
                        default_address=def_addr,
                        addresses=addrs,
                        orders_count=ent["orders_count"],
                        total_spent=ent["total_spent"],
                        last_order_id=_trunc(ent["last_order_id"], 64),
                        last_order_name=_trunc(ent["last_order_name"], 100),
                        last_order_at=ent["last_order_at"],
                        source="HARAVAN_ORDER_SEED",
                        is_decoy=False,
                        synced_at=now_utc,
                    )
                    try:
                        async with db.begin_nested():
                            db.add(new_row)
                            await db.flush()
                        by_id[new_row.id] = new_row
                        if cid:
                            by_hrv_id[cid] = new_row
                        if ph:
                            by_any_phone[ph] = new_row
                            if not cid:
                                by_unlinked_phone[ph] = new_row
                        created_cnt += 1
                    except IntegrityError:
                        conflict_clauses = [HaravanCustomer.id == row_id]
                        if cid:
                            conflict_clauses.append(HaravanCustomer.haravan_customer_id == _trunc(cid, 64))
                        conflict_row = (
                            await db.execute(select(HaravanCustomer).where(or_(*conflict_clauses)).limit(1))
                        ).scalar_one_or_none()
                        if conflict_row is not None and await _merge_seed_into_row(conflict_row):
                            updated_cnt += 1
                else:
                    if await _merge_seed_into_row(row):
                        updated_cnt += 1

            await db.commit()
            db.expunge_all()

        setting = await self.get_or_create_settings(db)
        setting.last_seeded_at = now_utc
        await db.commit()
        logger.info(
            "HaravanCustomerService seed xong từ %s đơn thật: tạo mới %s, cập nhật %s khách hàng.",
            scanned_orders,
            created_cnt,
            updated_cnt,
        )
        return {
            "scanned_orders": scanned_orders,
            "created": created_cnt,
            "updated": updated_cnt,
            "total_unique_customers": len(aggregated),
        }

    async def backfill_batch_from_haravan(
        self,
        db: AsyncSession,
        *,
        max_pages: int = 8,
        page_delay_seconds: float = 0.35,
    ) -> Dict[str, Any]:
        """Pull up to `max_pages` (x50) Haravan customers using strictly monotonic `since_id` cursor."""
        setting = await self.get_or_create_settings(db)
        if setting.backfill_completed:
            return {"completed": True, "fetched": 0, "upserted_real": 0, "skipped_decoy": 0}

        # Anchor incremental watermark at backfill start so edits made during the ~85m backfill
        # are captured by the first incremental sync after backfill completes.
        if (not setting.backfill_last_id or setting.backfill_last_id == "0") and setting.last_incremental_at is None:
            setting.last_incremental_at = datetime.now(timezone.utc)
            await db.commit()

        if setting.haravan_total_estimate is None:
            try:
                setting.haravan_total_estimate = await self.client.fetch_customers_count()
            except Exception:
                pass

        cursor_id = setting.backfill_last_id or "0"
        try:
            cursor_int = int(cursor_id)
        except (TypeError, ValueError):
            cursor_int = 0
            cursor_id = "0"

        total_fetched = 0
        total_real = 0
        total_decoy = 0
        completed = False
        stalled = False

        for page_idx in range(max(1, int(max_pages))):
            batch = await self.client.fetch_customers_page(since_id=cursor_id, order="id asc", limit=50)
            if not batch:
                completed = True
                break

            candidate_oids = [str(c.get("last_order_id")).strip() for c in batch if isinstance(c, dict) and c.get("last_order_id")]
            decoy_phones, decoy_order_ids = await self._load_decoy_sets(
                db, candidate_order_ids=candidate_oids
            )

            upserted_real, skipped_decoy, batch_cnt = await self._upsert_haravan_api_customers_batch(
                db, batch, decoy_phones, decoy_order_ids
            )
            total_fetched += batch_cnt
            total_real += upserted_real
            total_decoy += skipped_decoy

            # Strictly advance cursor to max numeric ID > current cursor_int
            numeric_ids = []
            for c in batch:
                if not isinstance(c, dict):
                    continue
                try:
                    numeric_ids.append(int(c.get("id")))
                except (TypeError, ValueError):
                    pass

            if not numeric_ids:
                logger.warning(
                    "HaravanCustomerService backfill stopped early: page returned no numeric customer IDs (cursor=%s).",
                    cursor_id,
                )
                setting.last_error = f"Backfill page at cursor={cursor_id} returned non-numeric IDs."
                stalled = True
                await db.commit()
                break

            max_id = max(numeric_ids)
            if max_id <= cursor_int:
                logger.warning(
                    "HaravanCustomerService backfill cursor stalled/non-monotonic (cursor=%s, max_id=%s).",
                    cursor_id,
                    max_id,
                )
                if len(batch) < 50:
                    completed = True
                else:
                    setting.last_error = f"Backfill cursor non-monotonic: cursor={cursor_id}, max_id={max_id}."
                    stalled = True
                    await db.commit()
                break

            cursor_int = max_id
            cursor_id = str(max_id)

            setting.backfill_last_id = cursor_id
            setting.backfill_synced_count = int(setting.backfill_synced_count or 0) + batch_cnt
            setting.last_error = None
            await db.commit()

            if len(batch) < 50:
                completed = True
                break
            if page_idx + 1 < max_pages and page_delay_seconds > 0:
                await asyncio.sleep(page_delay_seconds)

        if completed:
            setting.backfill_completed = True
            if setting.last_incremental_at is None:
                setting.last_incremental_at = datetime.now(timezone.utc)
            await db.commit()

        return {
            "completed": completed,
            "stalled": stalled,
            "cursor_id": cursor_id,
            "fetched": total_fetched,
            "upserted_real": total_real,
            "skipped_decoy": total_decoy,
        }

    async def sync_incremental_from_haravan(
        self,
        db: AsyncSession,
        *,
        max_pages: int = 10,
        catchup_mode: bool = False,
        start_page: int = 1,
        since_override: Optional[datetime] = None,
    ) -> Dict[str, Any]:
        """
        Pull newly created/updated Haravan customers since `last_incremental_at` (ordered `updated_at asc`).
        Preserves an explicit pagination anchor (`next_since_at`, `next_page`) across catch-up cycles so:
        - `updated_at_min` NEVER shifts forward while `page > 1` (preventing skipped post-watermark rows),
        - watermark NEVER regresses backward on >500-row bursts inside the 5-minute lookback window.
        """
        setting = await self.get_or_create_settings(db)
        now_utc = datetime.now(timezone.utc)
        last_inc_utc = _ensure_utc_dt(setting.last_incremental_at)
        override_utc = _ensure_utc_dt(since_override)
        if override_utc is not None:
            since_dt = override_utc
        elif last_inc_utc is not None:
            since_dt = last_inc_utc if catchup_mode else (last_inc_utc - timedelta(minutes=5))
        else:
            since_dt = now_utc - timedelta(hours=24)
        updated_min_iso = since_dt.strftime("%Y-%m-%dT%H:%M:%SZ")

        safe_max_pages = max(1, int(max_pages))
        safe_start_page = max(1, int(start_page))
        total_fetched = 0
        total_real = 0
        total_decoy = 0
        pages_fetched = 0
        last_batch_len = 0
        max_seen_updated_at: Optional[datetime] = None

        for page in range(safe_start_page, safe_start_page + safe_max_pages):
            batch = await self.client.fetch_customers_page(
                updated_at_min=updated_min_iso,
                order="updated_at asc",
                limit=50,
                page=page,
            )
            if not batch:
                last_batch_len = 0
                break
            pages_fetched += 1
            last_batch_len = len(batch)

            for c in batch:
                if isinstance(c, dict):
                    upd_dt = _ensure_utc_dt(HaravanOrder.parse_iso_datetime(c.get("updated_at")))
                    if upd_dt and (max_seen_updated_at is None or upd_dt > max_seen_updated_at):
                        max_seen_updated_at = upd_dt

            candidate_oids = [str(c.get("last_order_id")).strip() for c in batch if isinstance(c, dict) and c.get("last_order_id")]
            decoy_phones, decoy_order_ids = await self._load_decoy_sets(
                db, candidate_order_ids=candidate_oids
            )

            upserted_real, skipped_decoy, batch_cnt = await self._upsert_haravan_api_customers_batch(
                db, batch, decoy_phones, decoy_order_ids
            )
            total_fetched += batch_cnt
            total_real += upserted_real
            total_decoy += skipped_decoy
            if len(batch) < 50:
                break
            await asyncio.sleep(0.25)

        has_more = pages_fetched == safe_max_pages and last_batch_len == 50
        next_page = 1
        next_since_at: Optional[datetime] = None
        stalled = False
        try:
            setting.haravan_total_estimate = await self.client.fetch_customers_count()
        except Exception:
            pass
        if has_more:
            if max_seen_updated_at is not None:
                if max_seen_updated_at > since_dt:
                    # Strictly advance query anchor to max_seen_updated_at and reset page=1
                    # (never shift updated_at_min while keeping page > 1!).
                    if last_inc_utc is None or max_seen_updated_at > last_inc_utc:
                        setting.last_incremental_at = max_seen_updated_at
                    next_since_at = max_seen_updated_at
                    next_page = 1
                else:
                    # All fetched rows share exact same timestamp <= since_dt:
                    # keep exact same updated_at_min window and advance page offset monotonically.
                    next_since_at = since_dt
                    next_page = safe_start_page + pages_fetched
                    if next_page > MAX_INCREMENTAL_SAME_WINDOW_PAGE:
                        bumped = since_dt + timedelta(seconds=1)
                        setting.last_incremental_at = max(last_inc_utc, bumped) if last_inc_utc is not None else bumped
                        next_since_at = bumped
                        next_page = 1
            else:
                logger.warning(
                    "HaravanCustomerService incremental sync hit max_pages without parseable updated_at (since=%s).",
                    updated_min_iso,
                )
                setting.last_error = f"Incremental sync page cap without updated_at (since={updated_min_iso})."
                has_more = False
                stalled = True
                next_page = 1
                next_since_at = None
        else:
            setting.last_incremental_at = max(last_inc_utc, now_utc) if last_inc_utc is not None else now_utc
            next_page = 1
            next_since_at = None

        if not stalled:
            setting.last_error = None
        await db.commit()
        effective_wm = _ensure_utc_dt(setting.last_incremental_at)
        return {
            "updated_at_min": updated_min_iso,
            "fetched": total_fetched,
            "upserted_real": total_real,
            "skipped_decoy": total_decoy,
            "has_more": has_more,
            "next_page": next_page,
            "next_since_at": next_since_at.isoformat() if next_since_at else None,
            "effective_watermark": effective_wm.isoformat() if effective_wm else None,
            "stalled": stalled,
        }

    async def get_sync_status(self, db: AsyncSession) -> Dict[str, Any]:
        setting = await self.get_or_create_settings(db)
        active_cnt = int(
            (
                await db.execute(
                    select(func.count(HaravanCustomer.id)).where(HaravanCustomer.is_decoy == False)  # noqa: E712
                )
            ).scalar()
            or 0
        )
        decoy_cnt = int(
            (
                await db.execute(
                    select(func.count(HaravanCustomer.id)).where(HaravanCustomer.is_decoy == True)  # noqa: E712
                )
            ).scalar()
            or 0
        )
        local_cnt = int(
            (
                await db.execute(
                    select(func.count(HaravanCustomer.id)).where(
                        HaravanCustomer.is_decoy == False,  # noqa: E712
                        HaravanCustomer.source == "UMP_LOCAL",
                    )
                )
            ).scalar()
            or 0
        )
        raw_roles = setting.quick_order_allowed_roles
        if isinstance(raw_roles, list):
            safe_roles = [r for r in raw_roles if r in CONFIGURABLE_QUICK_ORDER_ROLES]
            if UserRole.SUPER_ADMIN.value not in safe_roles:
                safe_roles.insert(0, UserRole.SUPER_ADMIN.value)
        else:
            safe_roles = [UserRole.SUPER_ADMIN.value]
        return {
            "sync_enabled": bool(setting.sync_enabled),
            "backfill_completed": bool(setting.backfill_completed),
            "backfill_last_id": setting.backfill_last_id,
            "backfill_synced_count": int(setting.backfill_synced_count or 0),
            "haravan_total_estimate": setting.haravan_total_estimate,
            "active_customers_count": active_cnt,
            "decoy_filtered_count": decoy_cnt,
            "ump_local_customers_count": local_cnt,
            "last_seeded_at": setting.last_seeded_at.isoformat() if setting.last_seeded_at else None,
            "last_incremental_at": setting.last_incremental_at.isoformat() if setting.last_incremental_at else None,
            "last_error": setting.last_error,
            "quick_order_allowed_roles": safe_roles,
        }

    @staticmethod
    def serialize_customer(row: HaravanCustomer) -> Dict[str, Any]:
        return {
            "id": row.id,
            "haravan_customer_id": row.haravan_customer_id,
            "full_name": row.full_name,
            "first_name": row.first_name,
            "last_name": row.last_name,
            "phone": row.phone or row.phone_raw or "",
            "email": row.email or "",
            "default_address": row.default_address,
            "addresses": list(row.addresses or []),
            "orders_count": int(row.orders_count or 0),
            "total_spent": float(row.total_spent or 0.0),
            "last_order_name": row.last_order_name,
            "last_order_at": row.last_order_at.isoformat() if row.last_order_at else None,
            "note": row.note,
            "tags": row.tags,
            "group_name": row.group_name,
            "source": row.source,
        }

    async def search_customers(
        self,
        db: AsyncSession,
        q: str,
        *,
        limit: int = 15,
        allow_live_fallback: bool = False,
    ) -> List[Dict[str, Any]]:
        """
        Instant local-ONLY Quick Search over non-decoy customers in PostgreSQL `haravan_customers`
        by phone, name (accent-insensitive), email, or address.
        NEVER transmits customer phone numbers or search queries outbound to Haravan API
        (allow_live_fallback is kept strictly disabled to enforce the Zero-Haravan-Egress invariant).
        """
        if allow_live_fallback:
            raise ValueError(
                "Outbound Haravan customer live fallback is permanently disabled to enforce zero customer egress."
            )
        raw_q = str(q or "").strip()
        safe_limit = min(30, max(1, int(limit)))

        is_pg = (
            getattr(getattr(getattr(db, "bind", None), "dialect", None), "name", None)
            == "postgresql"
        )
        live_decoy_phones, _ = await self._load_decoy_sets(
            db, candidate_order_ids=[], use_phone_cache=True
        )
        # Use `== False` (OpExpr) to match PostgreSQL partial indexes `WHERE is_decoy = false`
        stmt = select(HaravanCustomer).where(HaravanCustomer.is_decoy == False)  # noqa: E712
        if live_decoy_phones:
            if is_pg:
                stmt = stmt.where(
                    or_(
                        HaravanCustomer.phone.is_(None),
                        HaravanCustomer.phone != func.all_(
                            literal(sorted(live_decoy_phones), type_=postgresql.ARRAY(String))
                        ),
                    )
                )
            elif len(live_decoy_phones) <= 500:
                stmt = stmt.where(
                    or_(
                        HaravanCustomer.phone.is_(None),
                        HaravanCustomer.phone.notin_(list(live_decoy_phones)),
                    )
                )

        norm_q_phone = normalize_vn_phone(raw_q)
        digits_only = re.sub(r"\D+", "", raw_q)
        accentless = strip_vi_accents(raw_q)
        is_phone_like = bool(raw_q) and not re.search(r"[a-zA-Z@]", accentless) and (bool(norm_q_phone) or len(digits_only) >= 3)

        if raw_q:
            if is_phone_like:
                needle = norm_q_phone or digits_only
                esc_needle = _escape_like(needle)
                # Avoid unindexed `phone.ilike('%...%')` inside OR — `phone` & `phone_raw` are already indexed in `search_text`
                # so PostgreSQL can use BitmapOr(ix_haravan_customers_active_phone, ix_haravan_customers_search_text_trgm).
                conditions = [HaravanCustomer.search_text.ilike(f"%{esc_needle}%", escape="\\")]
                if norm_q_phone:
                    conditions.insert(0, HaravanCustomer.phone == norm_q_phone)
                stmt = stmt.where(or_(*conditions))
            else:
                esc_accentless = _escape_like(accentless or raw_q.lower())
                stmt = stmt.where(HaravanCustomer.search_text.ilike(f"%{esc_accentless}%", escape="\\"))

        fetch_limit = min(60, safe_limit * 2) if live_decoy_phones else safe_limit
        stmt = stmt.order_by(
            HaravanCustomer.last_order_at.desc().nullslast(),
            HaravanCustomer.orders_count.desc(),
            HaravanCustomer.updated_at.desc(),
        ).limit(fetch_limit)

        rows = (await db.execute(stmt)).scalars().all()

        # Belt-and-suspenders post-filter: exclude any row carrying a decoy phone in secondary addresses
        if live_decoy_phones and rows:
            filtered_rows: List[HaravanCustomer] = []
            for r in rows:
                row_phones = self._collect_customer_doc_phones(
                    {
                        "phone": r.phone,
                        "default_address": r.default_address,
                        "addresses": r.addresses,
                    },
                    r.phone,
                    r.addresses,
                )
                if row_phones.intersection(live_decoy_phones):
                    continue
                filtered_rows.append(r)
            rows = filtered_rows

        # Rank exact phone prefix matches first
        if norm_q_phone or len(digits_only) >= 4:
            needle = norm_q_phone or digits_only
            rows = sorted(
                rows,
                key=lambda r: (
                    0 if (r.phone == needle) else (1 if (r.phone or "").startswith(needle) else 2),
                    -(int(r.orders_count or 0)),
                ),
            )

        return [self.serialize_customer(r) for r in rows[:safe_limit]]

    async def upsert_local_customer_from_quick_order(
        self,
        db: AsyncSession,
        *,
        customer_id: Optional[str],
        full_name: str,
        phone: str,
        email: Optional[str],
        shipping_address: Dict[str, Any],
        order_id: str,
        order_number: str,
        total_price: float,
    ) -> HaravanCustomer:
        """
        Upsert a customer locally inside `haravan_customers` after creating an UMP Quick Order.
        NEVER sends any write request to Haravan API (preserves customer phone privacy).
        Strictly blocks decoy phones/rows and prevents decoy resurrection or cross-customer IDOR overwrites.
        """
        now_utc = datetime.now(timezone.utc)
        norm_phone = normalize_vn_phone(phone)
        recipient_phone = normalize_vn_phone(shipping_address.get("phone") if isinstance(shipping_address, dict) else None)
        cand_phones = sorted({p for p in (norm_phone, recipient_phone) if p})

        decoy_phones, _ = await self._load_decoy_sets(db, candidate_order_ids=[])
        if any(p in decoy_phones for p in cand_phones):
            raise BadRequestError(
                "Số điện thoại khách hàng thuộc danh sách decoy/nội bộ, không thể sử dụng cho Tạo đơn nhanh."
            )

        clean_cid = str(customer_id).strip() if customer_id else None
        cand_ids = [x for x in (clean_cid, f"ump-{norm_phone}" if norm_phone else None) if x]

        # Reject if ANY existing HaravanCustomer flagged is_decoy=True matches customer_id, ump-<phone>, primary phone, or secondary address phone
        decoy_check_clauses = []
        if cand_ids:
            decoy_check_clauses.append(HaravanCustomer.id.in_(cand_ids))
        if cand_phones:
            decoy_check_clauses.append(HaravanCustomer.phone.in_(cand_phones))
            for p in cand_phones:
                decoy_check_clauses.append(
                    HaravanCustomer.search_text.ilike(f"%{_escape_like(p)}%", escape="\\")
                )
        if decoy_check_clauses:
            decoy_hits = (
                await db.execute(
                    select(HaravanCustomer).where(
                        HaravanCustomer.is_decoy == True,  # noqa: E712
                        or_(*decoy_check_clauses),
                    )
                )
            ).scalars().all()
            cand_phone_set = set(cand_phones)
            for hit in decoy_hits:
                if hit.id in cand_ids:
                    raise BadRequestError(
                        "Khách hàng được chọn thuộc danh sách decoy/nội bộ, không thể sử dụng cho Tạo đơn nhanh."
                    )
                hit_phones = self._collect_customer_doc_phones(
                    {"phone": hit.phone, "default_address": hit.default_address, "addresses": hit.addresses},
                    hit.phone,
                    hit.addresses,
                )
                if hit_phones.intersection(cand_phone_set):
                    raise BadRequestError(
                        "Số điện thoại khách hàng thuộc hồ sơ decoy/nội bộ, không thể sử dụng cho Tạo đơn nhanh."
                    )

        clean_name = _trunc(full_name, 255) or "Khách hàng"
        clean_email = _trunc(str(email or "").strip().lower(), 255)
        norm_addr = normalize_address_entry(shipping_address)
        is_pg = (
            getattr(getattr(getattr(db, "bind", None), "dialect", None), "name", None)
            == "postgresql"
        )

        # Acquire row locks in ONE canonically ordered query (ORDER BY id ASC FOR UPDATE)
        # to make AB-BA PostgreSQL deadlocks impossible and pick duplicate-phone owners deterministically.
        lookup_conds = []
        if clean_cid:
            lookup_conds.append(HaravanCustomer.id == clean_cid)
        if norm_phone:
            lookup_conds.append(HaravanCustomer.phone == norm_phone)

        locked_rows: List[HaravanCustomer] = []
        if lookup_conds:
            lock_stmt = (
                select(HaravanCustomer)
                .where(HaravanCustomer.is_decoy == False, or_(*lookup_conds))  # noqa: E712
                .order_by(HaravanCustomer.id.asc())
            )
            if is_pg:
                lock_stmt = lock_stmt.with_for_update()
            locked_rows = list((await db.execute(lock_stmt)).scalars().all())

        phone_candidates = [r for r in locked_rows if norm_phone and r.phone == norm_phone]
        phone_owner: Optional[HaravanCustomer] = None
        if phone_candidates:
            phone_candidates.sort(
                key=lambda r: (
                    -(int(r.orders_count or 0)),
                    -(_ensure_utc_dt(r.last_order_at).timestamp() if r.last_order_at else 0.0),
                    str(r.id),
                )
            )
            phone_owner = phone_candidates[0]

        row: Optional[HaravanCustomer] = None
        if clean_cid:
            candidate = next((r for r in locked_rows if r.id == clean_cid), None)
            # Prevent IDOR / accidental overwrite of another customer's record (including phoneless email-only accounts)
            if candidate is not None:
                if candidate.phone:
                    if not norm_phone or candidate.phone == norm_phone:
                        row = candidate
                else:
                    email_matches = bool(
                        clean_email
                        and candidate.email
                        and candidate.email.strip().lower() == clean_email
                    )
                    if email_matches and (phone_owner is None or phone_owner.id == candidate.id):
                        row = candidate

        if row is None and phone_owner is not None:
            row = phone_owner

        name_parts = clean_name.split(" ", 1)
        last_name = _trunc(name_parts[0], 120) if len(name_parts) > 1 else None
        first_name = _trunc(name_parts[1] if len(name_parts) > 1 else clean_name, 120)

        def _update_existing_row(target: HaravanCustomer) -> HaravanCustomer:
            merged_addrs = merge_address_lists(
                [norm_addr] if norm_addr else [],
                target.addresses or [],
            )
            target.full_name = clean_name or target.full_name
            if norm_phone:
                target.phone = _trunc(norm_phone, 32)
                target.phone_raw = _trunc(phone, 64) or target.phone_raw
            if clean_email:
                target.email = clean_email
            if norm_addr:
                target.default_address = norm_addr
            target.addresses = merged_addrs
            target.orders_count = int(target.orders_count or 0) + 1
            prev_spent = Decimal(str(target.total_spent or 0))
            add_spent = Decimal(str(total_price or 0))
            target.total_spent = float((prev_spent + add_spent).quantize(Decimal("0.01"), rounding=ROUND_HALF_UP))
            target.last_order_id = _trunc(order_id, 64)
            target.last_order_name = _trunc(order_number, 100)
            target.last_order_at = now_utc
            target.synced_at = now_utc
            target.search_text = build_customer_search_text(
                full_name=target.full_name,
                phone=target.phone,
                phone_raw=target.phone_raw,
                email=target.email,
                default_address=target.default_address,
                addresses=target.addresses,
            )
            return target

        if row is not None:
            return _update_existing_row(row)

        new_id = _trunc(f"ump-{norm_phone}", 80) if norm_phone else f"ump-{uuid.uuid4().hex[:12]}"
        addrs = [norm_addr] if norm_addr else []
        new_row = HaravanCustomer(
            id=new_id,
            haravan_customer_id=None,
            phone=_trunc(norm_phone, 32),
            phone_raw=_trunc(phone, 64),
            email=clean_email,
            first_name=first_name,
            last_name=last_name,
            full_name=clean_name,
            search_text=build_customer_search_text(
                full_name=clean_name,
                phone=norm_phone,
                phone_raw=phone,
                email=clean_email,
                default_address=norm_addr,
                addresses=addrs,
            ),
            default_address=norm_addr,
            addresses=addrs,
            orders_count=1,
            total_spent=float(Decimal(str(total_price or 0)).quantize(Decimal("0.01"), rounding=ROUND_HALF_UP)),
            last_order_id=_trunc(order_id, 64),
            last_order_name=_trunc(order_number, 100),
            last_order_at=now_utc,
            source="UMP_LOCAL",
            is_decoy=False,
            synced_at=now_utc,
        )
        try:
            async with db.begin_nested():
                db.add(new_row)
                await db.flush()
            return new_row
        except IntegrityError:
            # Concurrent Quick Order inserted `ump-<phone>` first — re-fetch WITHOUT is_decoy filter
            # so a decoy row occupying `ump-<phone>` can NEVER be bypassed via a new `ump-<uuid>` row.
            existing = (
                await db.execute(
                    select(HaravanCustomer).where(HaravanCustomer.id == new_id)
                )
            ).scalar_one_or_none()
            if existing is not None:
                if existing.is_decoy:
                    raise BadRequestError(
                        "Số điện thoại khách hàng thuộc hồ sơ decoy/nội bộ, không thể sử dụng cho Tạo đơn nhanh."
                    )
                return _update_existing_row(existing)
            raise

    # ==========================================================================
    # Cached Vietnam Geo Lookup (Haravan Official Provinces / Districts / Wards)
    # ==========================================================================

    @staticmethod
    def _lru_set(
        cache: "OrderedDict[int, Tuple[float, List[Dict[str, Any]]]]",
        key: int,
        value: Tuple[float, List[Dict[str, Any]]],
        max_size: int,
    ) -> None:
        cache[key] = value
        cache.move_to_end(key)
        while len(cache) > max_size:
            cache.popitem(last=False)

    async def get_provinces(self) -> List[Dict[str, Any]]:
        now_ts = time.monotonic()
        if self._geo_provinces_cache and (now_ts - self._geo_provinces_cache[0]) < GEO_CACHE_TTL_SECONDS:
            return [dict(item) for item in self._geo_provinces_cache[1]]
        if not self._geo_provinces_cache and now_ts < self._geo_provinces_err_until:
            raise AppException(
                message="Không thể tải danh sách Tỉnh/Thành phố từ Haravan lúc này. Vui lòng thử lại sau.",
                status_code=503,
                error_code="HARAVAN_GEO_UNAVAILABLE",
            )

        async with self._get_provinces_lock():
            now_ts = time.monotonic()
            if self._geo_provinces_cache and (now_ts - self._geo_provinces_cache[0]) < GEO_CACHE_TTL_SECONDS:
                return [dict(item) for item in self._geo_provinces_cache[1]]
            if not self._geo_provinces_cache and now_ts < self._geo_provinces_err_until:
                raise AppException(
                    message="Không thể tải danh sách Tỉnh/Thành phố từ Haravan lúc này. Vui lòng thử lại sau.",
                    status_code=503,
                    error_code="HARAVAN_GEO_UNAVAILABLE",
                )
            try:
                raw = await self.client.fetch_provinces()
                cleaned = []
                for p in raw:
                    if not isinstance(p, dict):
                        continue
                    p_id = _safe_int(p.get("id"))
                    if p_id is None:
                        continue
                    cleaned.append(
                        {
                            "id": p_id,
                            "code": str(p.get("code") or "").strip(),
                            "name": str(p.get("name") or "").strip(),
                        }
                    )
                cleaned.sort(
                    key=lambda p: (
                        0 if p["code"] == "HC" else (1 if p["code"] == "HI" else 2),
                        p["name"],
                    )
                )
                if cleaned:
                    self._geo_provinces_err_until = 0.0
                    self._geo_provinces_cache = (time.monotonic(), cleaned)
                    return [dict(item) for item in cleaned]
                if self._geo_provinces_cache:
                    cooldown_ts = time.monotonic() - GEO_CACHE_TTL_SECONDS + GEO_STALE_RETRY_COOLDOWN_SECONDS
                    self._geo_provinces_cache = (cooldown_ts, self._geo_provinces_cache[1])
                    return [dict(item) for item in self._geo_provinces_cache[1]]
                return []
            except Exception as exc:
                if self._geo_provinces_cache:
                    cooldown_ts = time.monotonic() - GEO_CACHE_TTL_SECONDS + GEO_STALE_RETRY_COOLDOWN_SECONDS
                    self._geo_provinces_cache = (cooldown_ts, self._geo_provinces_cache[1])
                    logger.warning("Haravan geo provinces refresh failed, serving stale cache (cooldown %ss): %s", int(GEO_STALE_RETRY_COOLDOWN_SECONDS), exc)
                    return [dict(item) for item in self._geo_provinces_cache[1]]
                self._geo_provinces_err_until = time.monotonic() + GEO_COLD_ERROR_COOLDOWN_SECONDS
                logger.warning("Haravan geo provinces fetch failed with no cache (cooldown %ss): %s", int(GEO_COLD_ERROR_COOLDOWN_SECONDS), exc)
                raise AppException(
                    message="Không thể tải danh sách Tỉnh/Thành phố từ Haravan lúc này. Vui lòng thử lại sau.",
                    status_code=503,
                    error_code="HARAVAN_GEO_UNAVAILABLE",
                ) from exc

    async def get_districts(self, province_id: int) -> List[Dict[str, Any]]:
        pid = int(province_id)
        now_ts = time.monotonic()
        cached = self._geo_districts_cache.get(pid)
        if cached and (now_ts - cached[0]) < GEO_CACHE_TTL_SECONDS:
            self._geo_districts_cache.move_to_end(pid)
            return [dict(item) for item in cached[1]]
        if not cached and now_ts < self._geo_districts_err_until.get(pid, 0.0):
            raise AppException(
                message="Không thể tải danh sách Quận/Huyện từ Haravan lúc này. Vui lòng thử lại sau.",
                status_code=503,
                error_code="HARAVAN_GEO_UNAVAILABLE",
            )

        # Validate province_id against cached provinces allowlist (fail closed when provinces list is empty)
        provinces = await self.get_provinces()
        valid_pids = {p_id for p in provinces if (p_id := _safe_int(p.get("id"))) is not None}
        if not valid_pids or pid not in valid_pids:
            return []

        lock = self._get_keyed_lock(self._geo_district_locks, pid, max_locks=200)
        async with lock:
            now_ts = time.monotonic()
            cached = self._geo_districts_cache.get(pid)
            if cached and (now_ts - cached[0]) < GEO_CACHE_TTL_SECONDS:
                self._geo_districts_cache.move_to_end(pid)
                return [dict(item) for item in cached[1]]
            if not cached and now_ts < self._geo_districts_err_until.get(pid, 0.0):
                raise AppException(
                    message="Không thể tải danh sách Quận/Huyện từ Haravan lúc này. Vui lòng thử lại sau.",
                    status_code=503,
                    error_code="HARAVAN_GEO_UNAVAILABLE",
                )
            try:
                raw = await self.client.fetch_districts(pid)
                cleaned = []
                for d in raw:
                    if not isinstance(d, dict):
                        continue
                    d_id = _safe_int(d.get("id"))
                    if d_id is None:
                        continue
                    cleaned.append(
                        {
                            "id": d_id,
                            "code": str(d.get("code") or "").strip(),
                            "name": str(d.get("name") or "").strip(),
                            "province_id": pid,
                        }
                    )
                if cleaned:
                    self._geo_districts_err_until.pop(pid, None)
                    self._lru_set(
                        self._geo_districts_cache,
                        pid,
                        (time.monotonic(), cleaned),
                        MAX_GEO_DISTRICTS_CACHE,
                    )
                    return [dict(item) for item in cleaned]
                if cached:
                    cooldown_ts = time.monotonic() - GEO_CACHE_TTL_SECONDS + GEO_STALE_RETRY_COOLDOWN_SECONDS
                    self._lru_set(self._geo_districts_cache, pid, (cooldown_ts, cached[1]), MAX_GEO_DISTRICTS_CACHE)
                    return [dict(item) for item in cached[1]]
                return []
            except Exception as exc:
                if cached:
                    cooldown_ts = time.monotonic() - GEO_CACHE_TTL_SECONDS + GEO_STALE_RETRY_COOLDOWN_SECONDS
                    self._lru_set(self._geo_districts_cache, pid, (cooldown_ts, cached[1]), MAX_GEO_DISTRICTS_CACHE)
                    logger.warning("Haravan geo districts(%s) refresh failed, serving stale cache: %s", pid, exc)
                    return [dict(item) for item in cached[1]]
                if len(self._geo_districts_err_until) > MAX_GEO_DISTRICTS_CACHE * 2:
                    self._geo_districts_err_until.clear()
                self._geo_districts_err_until[pid] = time.monotonic() + GEO_COLD_ERROR_COOLDOWN_SECONDS
                logger.warning("Haravan geo districts(%s) fetch failed with no cache (cooldown %ss): %s", pid, int(GEO_COLD_ERROR_COOLDOWN_SECONDS), exc)
                raise AppException(
                    message="Không thể tải danh sách Quận/Huyện từ Haravan lúc này. Vui lòng thử lại sau.",
                    status_code=503,
                    error_code="HARAVAN_GEO_UNAVAILABLE",
                ) from exc

    async def get_wards(self, district_id: int) -> List[Dict[str, Any]]:
        did = int(district_id)
        now_ts = time.monotonic()
        cached = self._geo_wards_cache.get(did)
        if cached and (now_ts - cached[0]) < GEO_CACHE_TTL_SECONDS:
            self._geo_wards_cache.move_to_end(did)
            return [dict(item) for item in cached[1]]
        if not (cached and cached[1]) and now_ts < self._geo_wards_err_until.get(did, 0.0):
            raise AppException(
                message="Không thể tải danh sách Phường/Xã từ Haravan lúc này. Vui lòng thử lại sau.",
                status_code=503,
                error_code="HARAVAN_GEO_UNAVAILABLE",
            )

        lock = self._get_keyed_lock(self._geo_ward_locks, did, max_locks=1000)
        async with lock:
            now_ts = time.monotonic()
            cached = self._geo_wards_cache.get(did)
            if cached and (now_ts - cached[0]) < GEO_CACHE_TTL_SECONDS:
                self._geo_wards_cache.move_to_end(did)
                return [dict(item) for item in cached[1]]
            if not (cached and cached[1]) and now_ts < self._geo_wards_err_until.get(did, 0.0):
                raise AppException(
                    message="Không thể tải danh sách Phường/Xã từ Haravan lúc này. Vui lòng thử lại sau.",
                    status_code=503,
                    error_code="HARAVAN_GEO_UNAVAILABLE",
                )
            try:
                raw = await self.client.fetch_wards(did)
                cleaned = [
                    {
                        "id": _safe_int(w.get("id")),
                        "code": str(w.get("code") or "").strip(),
                        "name": str(w.get("name") or "").strip(),
                        "district_id": did,
                    }
                    for w in raw
                    if isinstance(w, dict) and (w.get("code") or w.get("name"))
                ]
                if cleaned:
                    self._geo_wards_err_until.pop(did, None)
                    self._lru_set(
                        self._geo_wards_cache,
                        did,
                        (time.monotonic(), cleaned),
                        MAX_GEO_WARDS_CACHE,
                    )
                    return [dict(item) for item in cleaned]
                if cached and cached[1]:
                    cooldown_ts = time.monotonic() - GEO_CACHE_TTL_SECONDS + GEO_STALE_RETRY_COOLDOWN_SECONDS
                    self._lru_set(self._geo_wards_cache, did, (cooldown_ts, cached[1]), MAX_GEO_WARDS_CACHE)
                    return [dict(item) for item in cached[1]]
                # Short-TTL negative cache empty ward list to prevent repeated outbound calls for invalid district_id
                self._geo_wards_err_until.pop(did, None)
                neg_ts = time.monotonic() - GEO_CACHE_TTL_SECONDS + GEO_EMPTY_WARDS_TTL_SECONDS
                self._lru_set(self._geo_wards_cache, did, (neg_ts, []), MAX_GEO_WARDS_CACHE)
                return []
            except Exception as exc:
                if cached and cached[1]:
                    cooldown_ts = time.monotonic() - GEO_CACHE_TTL_SECONDS + GEO_STALE_RETRY_COOLDOWN_SECONDS
                    self._lru_set(self._geo_wards_cache, did, (cooldown_ts, cached[1]), MAX_GEO_WARDS_CACHE)
                    logger.warning("Haravan geo wards(%s) refresh failed, serving stale cache: %s", did, exc)
                    return [dict(item) for item in cached[1]]
                if len(self._geo_wards_err_until) > MAX_GEO_WARDS_CACHE * 2:
                    self._geo_wards_err_until.clear()
                self._geo_wards_err_until[did] = time.monotonic() + GEO_COLD_ERROR_COOLDOWN_SECONDS
                logger.warning("Haravan geo wards(%s) fetch failed with no cache (cooldown %ss): %s", did, int(GEO_COLD_ERROR_COOLDOWN_SECONDS), exc)
                raise AppException(
                    message="Không thể tải danh sách Phường/Xã từ Haravan lúc này. Vui lòng thử lại sau.",
                    status_code=503,
                    error_code="HARAVAN_GEO_UNAVAILABLE",
                ) from exc


haravan_customer_service = HaravanCustomerService()
