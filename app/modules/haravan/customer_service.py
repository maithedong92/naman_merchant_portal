import asyncio
from datetime import datetime, timedelta, timezone
import logging
import re
import time
from typing import Any, Dict, Iterable, List, Optional, Set, Tuple
import unicodedata
import uuid

from sqlalchemy import func, or_, select
from sqlalchemy.ext.asyncio import AsyncSession

from app.models.haravan_customer import (
    DEFAULT_QUICK_ORDER_ALLOWED_ROLES,
    HaravanCustomer,
    HaravanCustomerSyncSetting,
)
from app.models.haravan_decoy import HaravanDecoyOrder, HaravanDecoySetting
from app.models.haravan_order import HaravanOrder
from app.modules.haravan.client import HaravanClient

logger = logging.getLogger("naman_portal.haravan.customers")

GEO_CACHE_TTL_SECONDS = 24 * 3600
MAX_CUSTOMER_ADDRESSES = 20


def strip_vi_accents(text: Optional[str]) -> str:
    """Convert Vietnamese text into accent-free lowercase for fast fuzzy search."""
    if not text:
        return ""
    s = str(text).strip().replace("đ", "d").replace("Đ", "D")
    nfkd = unicodedata.normalize("NFD", s)
    cleaned = "".join(ch for ch in nfkd if unicodedata.category(ch) != "Mn")
    return re.sub(r"\s+", " ", cleaned).lower().strip()


def normalize_vn_phone(raw: Optional[str]) -> Optional[str]:
    """Normalize Vietnamese phone strings (e.g. +84 903.616.084 -> 0903616084)."""
    if not raw:
        return None
    digits = re.sub(r"\D+", "", str(raw))
    if not digits:
        return None
    if digits.startswith("84") and len(digits) in (11, 12):
        digits = "0" + digits[2:]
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
    """Build combined lowercase + accent-stripped searchable text for instant local matching."""
    parts: List[str] = []
    if full_name:
        parts.append(full_name)
        parts.append(strip_vi_accents(full_name))
    if phone:
        parts.append(phone)
    if phone_raw and phone_raw != phone:
        parts.append(phone_raw)
    if email:
        parts.append(email.lower())
    if isinstance(default_address, dict):
        fa = default_address.get("full_address") or default_address.get("address1") or ""
        if fa:
            parts.append(strip_vi_accents(fa))
    for addr in (addresses or [])[:3]:
        if isinstance(addr, dict):
            p = addr.get("phone")
            if p and p != phone:
                parts.append(str(p))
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
    - 10-minute incremental sync (`updated_at_min`).
    - Strict decoy customer filtering (`is_decoy=True` excluded from all search queries).
    - Local upsert when staff create a Quick Order on UMP (ZERO outbound Haravan push).
    - 24h in-memory cached Vietnam Provinces/Districts/Wards lookup from Haravan Geo API.
    """

    def __init__(self, client: Optional[HaravanClient] = None):
        self.client = client or HaravanClient()
        self._geo_provinces_cache: Optional[Tuple[float, List[Dict[str, Any]]]] = None
        self._geo_districts_cache: Dict[int, Tuple[float, List[Dict[str, Any]]]] = {}
        self._geo_wards_cache: Dict[int, Tuple[float, List[Dict[str, Any]]]] = {}

    async def close(self) -> None:
        await self.client.close()

    async def get_or_create_settings(self, db: AsyncSession) -> HaravanCustomerSyncSetting:
        setting = (
            await db.execute(
                select(HaravanCustomerSyncSetting).where(HaravanCustomerSyncSetting.id == "default")
            )
        ).scalar_one_or_none()
        if setting is None:
            setting = HaravanCustomerSyncSetting(
                id="default",
                sync_enabled=True,
                backfill_completed=False,
                backfill_synced_count=0,
                quick_order_allowed_roles=list(DEFAULT_QUICK_ORDER_ALLOWED_ROLES),
            )
            db.add(setting)
            await db.commit()
            await db.refresh(setting)
        return setting

    async def _load_decoy_sets(self, db: AsyncSession) -> Tuple[Set[str], Set[str]]:
        """Load decoy phone pool and decoy Haravan order IDs to guarantee zero decoy leakage."""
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

        decoy_order_rows = (
            await db.execute(select(HaravanDecoyOrder.haravan_order_id, HaravanDecoyOrder.customer_phone))
        ).all()
        decoy_order_ids: Set[str] = set()
        for oid, phone in decoy_order_rows:
            if oid:
                decoy_order_ids.add(str(oid).strip())
            norm_p = normalize_vn_phone(phone)
            if norm_p:
                decoy_phones.add(norm_p)

        return decoy_phones, decoy_order_ids

    @staticmethod
    def _is_decoy_customer_doc(
        cust_doc: Dict[str, Any],
        norm_phone: Optional[str],
        decoy_phones: Set[str],
        decoy_order_ids: Set[str],
    ) -> bool:
        if norm_phone and norm_phone in decoy_phones:
            return True
        last_oid = str(cust_doc.get("last_order_id") or "").strip()
        try:
            orders_cnt = int(cust_doc.get("orders_count") or 0)
        except (TypeError, ValueError):
            orders_cnt = 0
        if last_oid and last_oid in decoy_order_ids and orders_cnt <= 1:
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
            if norm_phone:
                phones_to_lookup.add(norm_phone)

            fn, ln, full_name = _extract_customer_full_name(raw, default_addr)
            email = str(raw.get("email") or "").strip().lower() or None
            is_decoy = self._is_decoy_customer_doc(raw, norm_phone, decoy_phones, decoy_order_ids)

            try:
                orders_count = int(raw.get("orders_count") or 0)
            except (TypeError, ValueError):
                orders_count = 0
            total_spent = HaravanOrder.parse_money(raw.get("total_spent")) or 0.0
            last_order_id = str(raw.get("last_order_id") or "").strip() or None
            last_order_name = str(raw.get("last_order_name") or "").strip() or None
            last_order_at = HaravanOrder.parse_iso_datetime(raw.get("last_order_date"))
            hrv_updated_at = HaravanOrder.parse_iso_datetime(raw.get("updated_at"))

            parsed_entries.append(
                {
                    "hrv_id": hrv_id,
                    "row_id": f"hrv-{hrv_id}",
                    "phone": norm_phone,
                    "phone_raw": raw_phone or None,
                    "email": email,
                    "first_name": fn or None,
                    "last_name": ln or None,
                    "full_name": full_name,
                    "default_address": default_addr,
                    "addresses": merged_addrs,
                    "orders_count": orders_count,
                    "total_spent": total_spent,
                    "last_order_id": last_order_id,
                    "last_order_name": last_order_name,
                    "last_order_at": last_order_at,
                    "note": str(raw.get("note") or "").strip() or None,
                    "tags": str(raw.get("tags") or "").strip() or None,
                    "group_name": str(raw.get("group_name") or "").strip() or None,
                    "is_decoy": is_decoy,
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
        for r in existing_rows:
            if r.haravan_customer_id:
                existing_by_hrv[r.haravan_customer_id] = r

        existing_seed_by_phone: Dict[str, HaravanCustomer] = {}
        if phones_to_lookup:
            seed_rows = (
                await db.execute(
                    select(HaravanCustomer).where(
                        HaravanCustomer.haravan_customer_id.is_(None),
                        HaravanCustomer.phone.in_(list(phones_to_lookup)),
                    )
                )
            ).scalars().all()
            for r in seed_rows:
                if r.phone and r.phone not in existing_seed_by_phone:
                    existing_seed_by_phone[r.phone] = r

        upserted_real = 0
        decoy_cnt = 0
        seen_in_batch: Set[str] = set()

        for ent in parsed_entries:
            hid = ent["hrv_id"]
            if hid in seen_in_batch:
                continue
            seen_in_batch.add(hid)

            row = existing_by_hrv.get(hid)
            if row is None and ent["phone"] and ent["phone"] in existing_seed_by_phone and not ent["is_decoy"]:
                # Upgrade local/seeded record with authoritative Haravan customer ID while preserving local addresses
                row = existing_seed_by_phone.pop(ent["phone"])
                row.haravan_customer_id = hid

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
                row = HaravanCustomer(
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
                db.add(row)
                existing_by_hrv[hid] = row
            else:
                # Preserve existing addresses merged with Haravan addresses
                merged_addrs = merge_address_lists(ent["addresses"], row.addresses or [])
                def_addr = ent["default_address"] or row.default_address or (merged_addrs[0] if merged_addrs else None)
                row.phone = ent["phone"] or row.phone
                row.phone_raw = ent["phone_raw"] or row.phone_raw
                row.email = ent["email"] or row.email
                row.first_name = ent["first_name"] or row.first_name
                row.last_name = ent["last_name"] or row.last_name
                if ent["full_name"] and ent["full_name"] != "Khách hàng":
                    row.full_name = ent["full_name"]
                row.default_address = def_addr
                row.addresses = merged_addrs
                row.orders_count = max(int(row.orders_count or 0), int(ent["orders_count"] or 0))
                row.total_spent = max(float(row.total_spent or 0.0), float(ent["total_spent"] or 0.0))
                if ent["last_order_id"]:
                    row.last_order_id = ent["last_order_id"]
                if ent["last_order_name"]:
                    row.last_order_name = ent["last_order_name"]
                if ent["last_order_at"] and (row.last_order_at is None or ent["last_order_at"] > row.last_order_at):
                    row.last_order_at = ent["last_order_at"]
                if ent["note"]:
                    row.note = ent["note"]
                if ent["tags"]:
                    row.tags = ent["tags"]
                if ent["group_name"]:
                    row.group_name = ent["group_name"]
                # Never re-flag a confirmed real local/seeded customer as decoy unless strictly decoy
                if row.source == "HARAVAN_API":
                    row.is_decoy = ent["is_decoy"]
                elif ent["is_decoy"] and int(row.orders_count or 0) == 0:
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

            if ent["is_decoy"]:
                decoy_cnt += 1
            else:
                upserted_real += 1

        await db.commit()
        return upserted_real, decoy_cnt, len(seen_in_batch)

    async def seed_customers_from_local_orders(self, db: AsyncSession, batch_size: int = 2000) -> Dict[str, Any]:
        """
        Immediately build customer directory from real historical `haravan_orders (is_decoy=false)`
        using fast keyset pagination (`id > last_id`) and minimal JSON sub-fields so 60k+ orders
        seed in a few seconds without hitting Postgres statement_timeout or high OFFSET scans.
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

            stmt = stmt.where(HaravanOrder.is_decoy.is_(False))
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
                    oid, order_number, cust_name, cust_phone, total_price, created_at, cust_raw, ship_raw, bill_raw = row_tuple
                    cust_obj = cust_raw if isinstance(cust_raw, dict) else {}
                    ship_addr = normalize_address_entry(ship_raw)
                    bill_addr = normalize_address_entry(bill_raw)
                    pl_email = None
                else:
                    oid, order_number, cust_name, cust_phone, total_price, created_at, payload = row_tuple
                    pl = payload if isinstance(payload, dict) else {}
                    cust_obj = pl.get("customer") if isinstance(pl.get("customer"), dict) else {}
                    ship_addr = normalize_address_entry(pl.get("shipping_address"))
                    bill_addr = normalize_address_entry(pl.get("billing_address"))
                    pl_email = pl.get("email")

                if str(oid) in decoy_order_ids:
                    continue
                best_addr = ship_addr or bill_addr

                raw_phone = (
                    cust_obj.get("phone")
                    or (best_addr.get("phone") if best_addr else None)
                    or cust_phone
                )
                norm_phone = normalize_vn_phone(raw_phone)
                if norm_phone and norm_phone in decoy_phones:
                    continue

                hrv_cid = str(cust_obj.get("id") or "").strip() or None
                if not hrv_cid and not norm_phone:
                    continue

                agg_key = f"cid:{hrv_cid}" if hrv_cid else f"ph:{norm_phone}"
                fn, ln, parsed_name = _extract_customer_full_name(cust_obj, best_addr)
                if parsed_name == "Khách hàng" and cust_name:
                    parsed_name = str(cust_name).strip()
                email = str(cust_obj.get("email") or pl_email or "").strip().lower() or None
                price_val = float(total_price or 0.0)

                ent = aggregated.get(agg_key)
                if ent is None:
                    aggregated[agg_key] = {
                        "haravan_customer_id": hrv_cid,
                        "phone": norm_phone,
                        "phone_raw": str(raw_phone or "").strip() or None,
                        "email": email,
                        "first_name": fn or None,
                        "last_name": ln or None,
                        "full_name": parsed_name or "Khách hàng",
                        "addresses": [a for a in (ship_addr, bill_addr) if a],
                        "orders_count": 1,
                        "total_spent": price_val,
                        "last_order_id": str(oid),
                        "last_order_name": order_number,
                        "last_order_at": created_at,
                    }
                else:
                    ent["orders_count"] += 1
                    ent["total_spent"] += price_val
                    if created_at and (ent["last_order_at"] is None or created_at > ent["last_order_at"]):
                        ent["last_order_at"] = created_at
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
                t["addresses"].extend(v["addresses"])
                aggregated.pop(k, None)

        now_utc = datetime.now(timezone.utc)
        existing_all = (
            await db.execute(select(HaravanCustomer))
        ).scalars().all()
        by_hrv_id = {r.haravan_customer_id: r for r in existing_all if r.haravan_customer_id}
        by_phone = {r.phone: r for r in existing_all if r.phone}
        by_id = {r.id: r for r in existing_all}

        created_cnt = 0
        updated_cnt = 0
        pending_writes = 0
        for ent in aggregated.values():
            cid = ent["haravan_customer_id"]
            ph = ent["phone"]
            row_id = f"hrv-{cid}" if cid else f"seed-{ph}"
            row = (by_hrv_id.get(cid) if cid else None) or by_id.get(row_id) or (by_phone.get(ph) if ph else None)
            addrs = merge_address_lists(ent["addresses"])
            def_addr = addrs[0] if addrs else None

            if row is None:
                row = HaravanCustomer(
                    id=row_id,
                    haravan_customer_id=cid,
                    phone=ph,
                    phone_raw=ent["phone_raw"],
                    email=ent["email"],
                    first_name=ent["first_name"],
                    last_name=ent["last_name"],
                    full_name=ent["full_name"],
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
                    last_order_id=ent["last_order_id"],
                    last_order_name=ent["last_order_name"],
                    last_order_at=ent["last_order_at"],
                    source="HARAVAN_ORDER_SEED",
                    is_decoy=False,
                    synced_at=now_utc,
                )
                db.add(row)
                by_id[row.id] = row
                if cid:
                    by_hrv_id[cid] = row
                if ph:
                    by_phone[ph] = row
                created_cnt += 1
            else:
                merged = merge_address_lists(row.addresses or [], addrs)
                row.addresses = merged
                if not row.default_address and def_addr:
                    row.default_address = def_addr
                row.orders_count = max(int(row.orders_count or 0), int(ent["orders_count"]))
                row.total_spent = max(float(row.total_spent or 0.0), float(ent["total_spent"]))
                if ent["last_order_at"] and (row.last_order_at is None or ent["last_order_at"] > row.last_order_at):
                    row.last_order_at = ent["last_order_at"]
                    row.last_order_name = ent["last_order_name"]
                    row.last_order_id = ent["last_order_id"]
                row.is_decoy = False
                row.search_text = build_customer_search_text(
                    full_name=row.full_name,
                    phone=row.phone,
                    phone_raw=row.phone_raw,
                    email=row.email,
                    default_address=row.default_address,
                    addresses=row.addresses,
                )
                updated_cnt += 1
            pending_writes += 1
            if pending_writes >= 1000:
                await db.commit()
                pending_writes = 0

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
        """Pull up to `max_pages` (x50) Haravan customers using resumable `since_id` cursor."""
        setting = await self.get_or_create_settings(db)
        if setting.backfill_completed:
            return {"completed": True, "fetched": 0, "upserted_real": 0, "skipped_decoy": 0}

        if setting.haravan_total_estimate is None:
            try:
                setting.haravan_total_estimate = await self.client.fetch_customers_count()
            except Exception:
                pass

        decoy_phones, decoy_order_ids = await self._load_decoy_sets(db)
        cursor_id = setting.backfill_last_id or "0"
        total_fetched = 0
        total_real = 0
        total_decoy = 0
        completed = False

        for page_idx in range(max(1, int(max_pages))):
            batch = await self.client.fetch_customers_page(since_id=cursor_id, order="id asc", limit=50)
            if not batch:
                completed = True
                break

            upserted_real, skipped_decoy, batch_cnt = await self._upsert_haravan_api_customers_batch(
                db, batch, decoy_phones, decoy_order_ids
            )
            total_fetched += batch_cnt
            total_real += upserted_real
            total_decoy += skipped_decoy

            # Advance cursor to max numeric ID returned on this page
            numeric_ids = []
            for c in batch:
                try:
                    numeric_ids.append(int(c.get("id")))
                except (TypeError, ValueError):
                    pass
            if numeric_ids:
                next_cursor = str(max(numeric_ids))
                if next_cursor == cursor_id:
                    completed = True
                    break
                cursor_id = next_cursor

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
            setting.last_incremental_at = datetime.now(timezone.utc)
            await db.commit()

        return {
            "completed": completed,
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
    ) -> Dict[str, Any]:
        """Pull newly created/updated Haravan customers since `last_incremental_at` (with 5-min overlap)."""
        setting = await self.get_or_create_settings(db)
        now_utc = datetime.now(timezone.utc)
        since_dt = (
            setting.last_incremental_at - timedelta(minutes=5)
            if setting.last_incremental_at
            else now_utc - timedelta(hours=24)
        )
        updated_min_iso = since_dt.astimezone(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")

        decoy_phones, decoy_order_ids = await self._load_decoy_sets(db)
        total_fetched = 0
        total_real = 0
        total_decoy = 0

        for page in range(1, max(1, int(max_pages)) + 1):
            batch = await self.client.fetch_customers_page(
                updated_at_min=updated_min_iso,
                limit=50,
                page=page,
            )
            if not batch:
                break
            upserted_real, skipped_decoy, batch_cnt = await self._upsert_haravan_api_customers_batch(
                db, batch, decoy_phones, decoy_order_ids
            )
            total_fetched += batch_cnt
            total_real += upserted_real
            total_decoy += skipped_decoy
            if len(batch) < 50:
                break
            await asyncio.sleep(0.25)

        try:
            setting.haravan_total_estimate = await self.client.fetch_customers_count()
        except Exception:
            pass
        setting.last_incremental_at = now_utc
        setting.last_error = None
        await db.commit()
        return {
            "updated_at_min": updated_min_iso,
            "fetched": total_fetched,
            "upserted_real": total_real,
            "skipped_decoy": total_decoy,
        }

    async def get_sync_status(self, db: AsyncSession) -> Dict[str, Any]:
        setting = await self.get_or_create_settings(db)
        active_cnt = int(
            (
                await db.execute(
                    select(func.count(HaravanCustomer.id)).where(HaravanCustomer.is_decoy.is_(False))
                )
            ).scalar()
            or 0
        )
        decoy_cnt = int(
            (
                await db.execute(
                    select(func.count(HaravanCustomer.id)).where(HaravanCustomer.is_decoy.is_(True))
                )
            ).scalar()
            or 0
        )
        local_cnt = int(
            (
                await db.execute(
                    select(func.count(HaravanCustomer.id)).where(
                        HaravanCustomer.is_decoy.is_(False),
                        HaravanCustomer.source == "UMP_LOCAL",
                    )
                )
            ).scalar()
            or 0
        )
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
            "quick_order_allowed_roles": list(
                setting.quick_order_allowed_roles or DEFAULT_QUICK_ORDER_ALLOWED_ROLES
            ),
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
        allow_live_fallback: bool = True,
    ) -> List[Dict[str, Any]]:
        """
        Instant local Quick Search over non-decoy customers by phone, name (accent-insensitive),
        email, or address. Optionally falls back to Haravan read-only query if backfill is still
        in progress and a full phone number wasn't found locally yet.
        """
        raw_q = str(q or "").strip()
        safe_limit = min(30, max(1, int(limit)))

        stmt = select(HaravanCustomer).where(HaravanCustomer.is_decoy.is_(False))
        norm_q_phone = normalize_vn_phone(raw_q)
        digits_only = re.sub(r"\D+", "", raw_q)
        accentless = strip_vi_accents(raw_q)

        if raw_q:
            conditions = []
            if norm_q_phone:
                conditions.append(HaravanCustomer.phone == norm_q_phone)
                conditions.append(HaravanCustomer.phone.ilike(f"%{norm_q_phone}%"))
            elif len(digits_only) >= 3:
                conditions.append(HaravanCustomer.phone.ilike(f"%{digits_only}%"))
            if accentless:
                conditions.append(HaravanCustomer.search_text.ilike(f"%{accentless}%"))
            conditions.append(HaravanCustomer.full_name.ilike(f"%{raw_q}%"))
            conditions.append(HaravanCustomer.email.ilike(f"%{raw_q}%"))
            stmt = stmt.where(or_(*conditions))

        stmt = stmt.order_by(
            HaravanCustomer.last_order_at.desc().nullslast(),
            HaravanCustomer.orders_count.desc(),
            HaravanCustomer.updated_at.desc(),
        ).limit(safe_limit)

        rows = (await db.execute(stmt)).scalars().all()

        # Live read-only fallback when searching a specific phone number while backfill is still running
        if not rows and allow_live_fallback and norm_q_phone:
            setting = await self.get_or_create_settings(db)
            if not setting.backfill_completed:
                try:
                    live_batch = await self.client.fetch_customers_page(query=norm_q_phone, limit=10)
                    if live_batch:
                        decoy_phones, decoy_order_ids = await self._load_decoy_sets(db)
                        await self._upsert_haravan_api_customers_batch(
                            db, live_batch, decoy_phones, decoy_order_ids
                        )
                        rows = (await db.execute(stmt)).scalars().all()
                except Exception as live_ex:
                    logger.debug("Haravan live customer fallback skipped: %s", live_ex)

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

        return [self.serialize_customer(r) for r in rows]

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
        """
        now_utc = datetime.now(timezone.utc)
        norm_phone = normalize_vn_phone(phone)
        clean_name = str(full_name or "").strip() or "Khách hàng"
        clean_email = str(email or "").strip().lower() or None
        norm_addr = normalize_address_entry(shipping_address)

        row: Optional[HaravanCustomer] = None
        if customer_id:
            row = (
                await db.execute(select(HaravanCustomer).where(HaravanCustomer.id == str(customer_id).strip()))
            ).scalar_one_or_none()
        if row is None and norm_phone:
            row = (
                await db.execute(
                    select(HaravanCustomer)
                    .where(HaravanCustomer.phone == norm_phone, HaravanCustomer.is_decoy.is_(False))
                    .limit(1)
                )
            ).scalar_one_or_none()

        name_parts = clean_name.split(" ", 1)
        last_name = name_parts[0] if len(name_parts) > 1 else ""
        first_name = name_parts[1] if len(name_parts) > 1 else clean_name

        if row is None:
            new_id = f"ump-{norm_phone}" if norm_phone else f"ump-{uuid.uuid4().hex[:12]}"
            # Avoid PK collision if a decoy row somehow held `ump-<phone>`
            existing_pk = (
                await db.execute(select(HaravanCustomer.id).where(HaravanCustomer.id == new_id))
            ).scalar_one_or_none()
            if existing_pk:
                new_id = f"ump-{uuid.uuid4().hex[:12]}"

            addrs = [norm_addr] if norm_addr else []
            row = HaravanCustomer(
                id=new_id,
                haravan_customer_id=None,
                phone=norm_phone,
                phone_raw=str(phone or "").strip() or None,
                email=clean_email,
                first_name=first_name or None,
                last_name=last_name or None,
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
                total_spent=float(total_price or 0.0),
                last_order_id=order_id,
                last_order_name=order_number,
                last_order_at=now_utc,
                source="UMP_LOCAL",
                is_decoy=False,
                synced_at=now_utc,
            )
            db.add(row)
        else:
            merged_addrs = merge_address_lists(
                [norm_addr] if norm_addr else [],
                row.addresses or [],
            )
            row.full_name = clean_name or row.full_name
            if norm_phone:
                row.phone = norm_phone
                row.phone_raw = str(phone or "").strip() or row.phone_raw
            if clean_email:
                row.email = clean_email
            if norm_addr:
                row.default_address = norm_addr
            row.addresses = merged_addrs
            row.orders_count = int(row.orders_count or 0) + 1
            row.total_spent = float(row.total_spent or 0.0) + float(total_price or 0.0)
            row.last_order_id = order_id
            row.last_order_name = order_number
            row.last_order_at = now_utc
            row.is_decoy = False
            row.synced_at = now_utc
            row.search_text = build_customer_search_text(
                full_name=row.full_name,
                phone=row.phone,
                phone_raw=row.phone_raw,
                email=row.email,
                default_address=row.default_address,
                addresses=row.addresses,
            )

        return row

    # ==========================================================================
    # Cached Vietnam Geo Lookup (Haravan Official Provinces / Districts / Wards)
    # ==========================================================================

    async def get_provinces(self) -> List[Dict[str, Any]]:
        now_ts = time.monotonic()
        if self._geo_provinces_cache and (now_ts - self._geo_provinces_cache[0]) < GEO_CACHE_TTL_SECONDS:
            return self._geo_provinces_cache[1]
        raw = await self.client.fetch_provinces()
        cleaned = [
            {
                "id": int(p["id"]),
                "code": str(p.get("code") or "").strip(),
                "name": str(p.get("name") or "").strip(),
            }
            for p in raw
            if isinstance(p, dict) and p.get("id") is not None
        ]
        # Prioritize Ho Chi Minh City & Ha Noi at the top for fast selection
        cleaned.sort(
            key=lambda p: (
                0 if p["code"] == "HC" else (1 if p["code"] == "HI" else 2),
                p["name"],
            )
        )
        self._geo_provinces_cache = (now_ts, cleaned)
        return cleaned

    async def get_districts(self, province_id: int) -> List[Dict[str, Any]]:
        pid = int(province_id)
        now_ts = time.monotonic()
        cached = self._geo_districts_cache.get(pid)
        if cached and (now_ts - cached[0]) < GEO_CACHE_TTL_SECONDS:
            return cached[1]
        raw = await self.client.fetch_districts(pid)
        cleaned = [
            {
                "id": int(d["id"]),
                "code": str(d.get("code") or "").strip(),
                "name": str(d.get("name") or "").strip(),
                "province_id": pid,
            }
            for d in raw
            if isinstance(d, dict) and d.get("id") is not None
        ]
        self._geo_districts_cache[pid] = (now_ts, cleaned)
        return cleaned

    async def get_wards(self, district_id: int) -> List[Dict[str, Any]]:
        did = int(district_id)
        now_ts = time.monotonic()
        cached = self._geo_wards_cache.get(did)
        if cached and (now_ts - cached[0]) < GEO_CACHE_TTL_SECONDS:
            return cached[1]
        raw = await self.client.fetch_wards(did)
        cleaned = [
            {
                "id": int(w["id"]) if w.get("id") is not None else None,
                "code": str(w.get("code") or "").strip(),
                "name": str(w.get("name") or "").strip(),
                "district_id": did,
            }
            for w in raw
            if isinstance(w, dict) and (w.get("code") or w.get("name"))
        ]
        self._geo_wards_cache[did] = (now_ts, cleaned)
        return cleaned


haravan_customer_service = HaravanCustomerService()
