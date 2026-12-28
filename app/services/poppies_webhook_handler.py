"""
Poppies ERP Outbox Webhook Processor (`PricingOutboxDispatcher` Consumer).
Guarantees Idempotency, Out-of-Order Timestamp Protection, and Fail-Closed Price Updates.
Conforms strictly to Sections 4.3, 5.2, and 6.1 of INTEGRATION_REPORT_FOR_AI_POS_AND_UMP.md.
"""

from datetime import datetime, timezone
import logging
import time
from typing import Any, Dict, List, Optional, Tuple
from sqlalchemy import select
from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.orm.attributes import flag_modified

from app.core.exceptions import BadRequestError
from app.core.security import redact_sensitive_headers
from app.models.channel import Channel
from app.models.product import ChannelProductMapping, Product
from app.models.sync_log import WebhookAuditLog
from app.services.poppies_channel_push import (
    normalize_conversion_rate,
    normalize_optional_channel_name,
    propagate_channel_menu_to_external_channel,
    propagate_channel_names_to_external_channel,
    propagate_skus_to_external_channel,
)
from app.services.poppies_channels import is_valid_channel_code, normalize_channel_code
from app.services.poppies_client import PoppiesClient
from app.services.poppies_kit_service import (
    KIT_WEBHOOK_TYPES,
    PROPAGATED_EXTERNAL_CHANNELS,
    poppies_kit_service,
)

logger = logging.getLogger("naman_portal.poppies_webhook")


def parse_iso_timestamp(raw_ts: Optional[str]) -> Optional[datetime]:
    """Parse ISO-8601 timestamp safely into UTC-aware datetime for out-of-order checks."""
    if not raw_ts or not isinstance(raw_ts, str):
        return None
    try:
        cleaned = raw_ts.strip().replace("Z", "+00:00")
        dt = datetime.fromisoformat(cleaned)
        if dt.tzinfo is None:
            dt = dt.replace(tzinfo=timezone.utc)
        return dt.astimezone(timezone.utc)
    except Exception:
        return None


def _safe_flag_modified(instance: Any, attr_name: str) -> None:
    try:
        flag_modified(instance, attr_name)
    except Exception:
        pass


_SKU_REMOTE_CACHE: Dict[str, Tuple[float, Dict[str, Any]]] = {}
_SKU_REMOTE_CACHE_TTL_SEC = 5.0
_PROMO_WEBHOOK_TYPES = frozenset({
    "PROMOTION_CREATED",
    "PROMOTION_ACTIVATED",
    "PROMOTION_UPDATED",
    "PROMOTION_DEACTIVATED",
    "PROMOTION_ENDED",
})


class PoppiesOutboxWebhookMixin:
    """Mixin handling real-time Outbox Webhook events pushed from Poppies ERP."""

    client: PoppiesClient

    async def _get_or_create_channel(self, db: AsyncSession, channel_code: str) -> Channel:
        raise NotImplementedError

    @staticmethod
    def _parse_channel_name_entry(
        entry: Dict[str, Any],
        default_channel: str,
        default_action: str = "UPDATE",
    ) -> Tuple[str, Optional[str], Optional[str], str]:
        ch_raw = str(
            entry.get("channel_code") or entry.get("channelCode") or default_channel or ""
        ).strip()
        vi_val = normalize_optional_channel_name(
            entry.get("custom_name_vi")
            if "custom_name_vi" in entry
            else (
                entry.get("customNameVi")
                if "customNameVi" in entry
                else (
                    entry.get("vi")
                    if "vi" in entry
                    else (
                        entry.get("custom_vi")
                        if "custom_vi" in entry
                        else entry.get("customVi")
                    )
                )
            )
        )
        en_val = normalize_optional_channel_name(
            entry.get("custom_name_en")
            if "custom_name_en" in entry
            else (
                entry.get("customNameEn")
                if "customNameEn" in entry
                else (
                    entry.get("en")
                    if "en" in entry
                    else (
                        entry.get("custom_en")
                        if "custom_en" in entry
                        else entry.get("customEn")
                    )
                )
            )
        )
        act_raw = str(entry.get("action") or default_action or "").strip().upper()
        if not act_raw:
            act_raw = "RESET" if (vi_val is None and en_val is None) else "UPDATE"
        elif act_raw != "RESET" and vi_val is None and en_val is None:
            act_raw = "RESET"
        return ch_raw, vi_val, en_val, act_raw

    async def _collect_channel_name_updates(
        self,
        payload: Dict[str, Any],
        channel_raw: str,
        clean_affected_skus: List[str],
        is_full_catalog: bool,
    ) -> Dict[Tuple[str, str], Tuple[Optional[str], Optional[str], str]]:
        """
        Collect normalized `{(sku, canonical_channel_code): (vi, en, action)}` updates from
        inline webhook maps, single-SKU root payloads, or `/api/v1/ump/channel-names` pull API.
        """
        updates: Dict[Tuple[str, str], Tuple[Optional[str], Optional[str], str]] = {}
        root_action = str(payload.get("action") or "").strip().upper()

        raw_map = (
            payload.get("channel_names")
            if isinstance(payload.get("channel_names"), dict)
            else payload.get("channelNames")
        )
        if isinstance(raw_map, dict):
            for raw_sku, raw_val in raw_map.items():
                sku = str(raw_sku or "").strip()
                if not sku:
                    continue
                if isinstance(raw_val, list):
                    for item_entry in raw_val:
                        if not isinstance(item_entry, dict):
                            continue
                        ch_raw, vi_v, en_v, act_v = self._parse_channel_name_entry(
                            item_entry, channel_raw, root_action
                        )
                        if ch_raw.upper() != "ALL" and is_valid_channel_code(ch_raw):
                            updates[(sku, normalize_channel_code(ch_raw))] = (vi_v, en_v, act_v)
                elif isinstance(raw_val, dict):
                    has_direct = any(
                        k in raw_val
                        for k in (
                            "channel_code",
                            "channelCode",
                            "vi",
                            "en",
                            "custom_name_vi",
                            "customNameVi",
                            "custom_name_en",
                            "customNameEn",
                            "action",
                        )
                    )
                    if has_direct:
                        ch_raw, vi_v, en_v, act_v = self._parse_channel_name_entry(
                            raw_val, channel_raw, root_action
                        )
                        if ch_raw.upper() != "ALL" and is_valid_channel_code(ch_raw):
                            updates[(sku, normalize_channel_code(ch_raw))] = (vi_v, en_v, act_v)
                    else:
                        for ch_k, ch_entry in raw_val.items():
                            if not isinstance(ch_entry, dict):
                                continue
                            ch_raw, vi_v, en_v, act_v = self._parse_channel_name_entry(
                                ch_entry, str(ch_k), root_action
                            )
                            if ch_raw.upper() != "ALL" and is_valid_channel_code(ch_raw):
                                updates[(sku, normalize_channel_code(ch_raw))] = (vi_v, en_v, act_v)

        root_sku = str(
            payload.get("sku")
            or payload.get("skuCode")
            or (clean_affected_skus[0] if len(clean_affected_skus) == 1 else "")
            or ""
        ).strip()
        has_root_name_fields = any(
            k in payload
            for k in ("custom_name_vi", "customNameVi", "vi", "custom_name_en", "customNameEn", "en", "action")
        )
        if (
            root_sku
            and has_root_name_fields
            and channel_raw.upper() != "ALL"
            and is_valid_channel_code(channel_raw)
        ):
            _, vi_v, en_v, act_v = self._parse_channel_name_entry(payload, channel_raw, root_action)
            updates.setdefault((root_sku, normalize_channel_code(channel_raw)), (vi_v, en_v, act_v))

        needs_pull = bool(
            is_full_catalog
            or len(clean_affected_skus) > 200
            or (clean_affected_skus and not updates)
            or (not updates and not has_root_name_fields)
        )
        if not needs_pull:
            return updates

        pull_channel = None if channel_raw.upper() == "ALL" else normalize_channel_code(channel_raw)
        try:
            pulled_rows: List[Dict[str, Any]] = []
            if clean_affected_skus and not is_full_catalog:
                for idx in range(0, len(clean_affected_skus), 200):
                    chunk = clean_affected_skus[idx : idx + 200]
                    res = await self.client.get_channel_names(
                        channel_code=pull_channel,
                        skus=chunk,
                        only_custom=False,
                        limit=1000,
                        offset=0,
                    )
                    items = res.get("items") or res.get("channel_names") or []
                    if isinstance(items, list):
                        pulled_rows.extend(items)
            else:
                offset = 0
                limit = 500
                since_val = payload.get("since")
                for _ in range(50):
                    res = await self.client.get_channel_names(
                        channel_code=pull_channel,
                        since=since_val,
                        only_custom=True,
                        limit=limit,
                        offset=offset,
                    )
                    items = res.get("items") or res.get("channel_names") or []
                    if not isinstance(items, list) or not items:
                        break
                    pulled_rows.extend(items)
                    total = int(res.get("total") or 0)
                    offset += len(items)
                    if len(items) < limit or (total > 0 and offset >= total):
                        break

            for row in pulled_rows:
                if not isinstance(row, dict):
                    continue
                sku = str(row.get("sku") or row.get("skuCode") or "").strip()
                if not sku:
                    continue
                if isinstance(row.get("channels"), list):
                    for ch_row in row["channels"]:
                        if not isinstance(ch_row, dict):
                            continue
                        ch_raw, vi_v, en_v, act_v = self._parse_channel_name_entry(
                            ch_row, channel_raw
                        )
                        if ch_raw.upper() != "ALL" and is_valid_channel_code(ch_raw):
                            updates[(sku, normalize_channel_code(ch_raw))] = (vi_v, en_v, act_v)
                else:
                    ch_raw, vi_v, en_v, act_v = self._parse_channel_name_entry(row, channel_raw)
                    if ch_raw.upper() != "ALL" and is_valid_channel_code(ch_raw):
                        updates[(sku, normalize_channel_code(ch_raw))] = (vi_v, en_v, act_v)

            # Ensure explicit RESET batch targets still clear overrides if absent in remote response
            if root_action == "RESET" and pull_channel and is_valid_channel_code(pull_channel):
                for sku in clean_affected_skus:
                    updates.setdefault((sku, pull_channel), (None, None, "RESET"))
        except Exception as pull_ex:
            logger.warning(
                f"Fail-Closed: không thể pull /api/v1/ump/channel-names từ Poppies ({pull_ex})"
            )

        return updates

    async def _handle_channel_name_updated_webhook(
        self,
        db: AsyncSession,
        payload: Dict[str, Any],
        event_id: str,
        event_type: str,
        channel_raw: str,
        branch_code: str,
        clean_affected_skus: List[str],
        is_full_catalog: bool,
        incoming_ts: Optional[datetime],
        incoming_ts_iso: str,
        headers: Dict[str, str],
    ) -> Dict[str, Any]:
        """Handle real-time `CHANNEL_NAME_UPDATED` (CREATE/UPDATE/RESET, VI/EN, dynamic channels)."""
        updates = await self._collect_channel_name_updates(
            payload=payload,
            channel_raw=channel_raw,
            clean_affected_skus=clean_affected_skus,
            is_full_catalog=is_full_catalog,
        )
        if not updates:
            if event_id:
                db.add(
                    WebhookAuditLog(
                        channel_code="POPPIES_ERP",
                        event_type=event_type,
                        idempotency_key=event_id,
                        headers=headers,
                        payload=payload,
                        response_status=200,
                    )
                )
                try:
                    await db.commit()
                except IntegrityError:
                    await db.rollback()
                    return {
                        "success": True,
                        "event_id": event_id,
                        "duplicate": True,
                        "processed_count": 0,
                        "external_channel_sync": [],
                        "message": f"Sự kiện {event_id} đã được xử lý đồng thời (Idempotent).",
                    }
            return {
                "success": True,
                "event_id": event_id or None,
                "processed_count": 0,
                "skipped_out_of_order": 0,
                "external_channel_sync": [],
                "message": "Không có tên kênh tùy chỉnh cần cập nhật.",
            }

        target_skus = list(dict.fromkeys(sku for sku, _ in updates.keys()))
        prod_by_sku: Dict[str, Product] = {}
        for idx in range(0, len(target_skus), 1000):
            chunk = target_skus[idx : idx + 1000]
            p_res = await db.execute(select(Product).where(Product.sku.in_(chunk)))
            for p in p_res.scalars().all():
                prod_by_sku[str(p.sku)] = p

        target_channel_codes = list(dict.fromkeys(ch for _, ch in updates.keys()))
        channel_cache: Dict[str, Channel] = {}
        for canon_ch in target_channel_codes:
            channel_cache[canon_ch] = await self._get_or_create_channel(db, canon_ch)

        prod_ids = [str(p.id) for p in prod_by_sku.values()]
        chan_ids = [str(c.id) for c in channel_cache.values()]
        existing_mappings: Dict[Tuple[str, str], ChannelProductMapping] = {}
        if prod_ids and chan_ids:
            m_res = await db.execute(
                select(ChannelProductMapping).where(
                    ChannelProductMapping.product_id.in_(prod_ids),
                    ChannelProductMapping.channel_id.in_(chan_ids),
                )
            )
            for m in m_res.scalars().all():
                existing_mappings[(str(m.product_id), str(m.channel_id))] = m

        now_iso = datetime.now(timezone.utc).isoformat()
        updated_count = 0
        reset_count = 0
        skipped_stale = 0
        changed_skus_by_channel: Dict[str, List[str]] = {}

        for (sku, canon_ch), (vi_val, en_val, action) in updates.items():
            prod = prod_by_sku.get(sku)
            ch_obj = channel_cache.get(canon_ch)
            if not prod or not ch_obj:
                continue

            pair_key = (str(prod.id), str(ch_obj.id))
            mapping = existing_mappings.get(pair_key)
            if mapping and mapping.channel_sync_payload and incoming_ts:
                prev_ts = parse_iso_timestamp(
                    mapping.channel_sync_payload.get("channel_name_event_timestamp")
                )
                if prev_ts and incoming_ts < prev_ts:
                    skipped_stale += 1
                    continue

            is_reset = (action == "RESET") or (vi_val is None and en_val is None)
            target_vi = None if is_reset else vi_val
            target_en = None if is_reset else en_val

            merged_meta = dict(mapping.channel_sync_payload or {}) if mapping else {}
            merged_meta.update(
                {
                    "channel_name_event_id": event_id or None,
                    "channel_name_event_timestamp": incoming_ts_iso,
                    "channel_name_action": "RESET" if is_reset else (action or "UPDATE"),
                    "channel_name_synced_at": now_iso,
                }
            )

            name_changed = False
            if mapping is None:
                if is_reset:
                    continue
                mapping = ChannelProductMapping(
                    product_id=prod.id,
                    channel_id=ch_obj.id,
                    custom_price=None,
                    custom_name_vi=target_vi,
                    custom_name_en=target_en,
                    is_enabled=bool(prod.is_active),
                    channel_sync_payload=merged_meta,
                )
                db.add(mapping)
                existing_mappings[pair_key] = mapping
                name_changed = True
            else:
                if mapping.custom_name_vi != target_vi or mapping.custom_name_en != target_en:
                    name_changed = True
                mapping.custom_name_vi = target_vi
                mapping.custom_name_en = target_en
                mapping.channel_sync_payload = merged_meta
                _safe_flag_modified(mapping, "channel_sync_payload")

            updated_count += 1
            if is_reset:
                reset_count += 1
            if name_changed or action == "RESET":
                changed_skus_by_channel.setdefault(canon_ch, []).append(sku)

        if event_id:
            db.add(
                WebhookAuditLog(
                    channel_code="POPPIES_ERP",
                    event_type=event_type,
                    idempotency_key=event_id,
                    headers=headers,
                    payload=payload,
                    response_status=200,
                )
            )

        try:
            await db.commit()
        except IntegrityError:
            await db.rollback()
            logger.warning(
                f"Concurrent CHANNEL_NAME_UPDATED webhook conflict resolved via rollback for event_id={event_id}"
            )
            return {
                "success": True,
                "event_id": event_id or None,
                "duplicate": True,
                "processed_count": 0,
                "skipped_out_of_order": skipped_stale,
                "external_channel_sync": [],
                "message": f"Sự kiện {event_id} đã được xử lý đồng thời (Idempotent).",
            }

        ext_sync: List[Dict[str, Any]] = []
        for ch_code, ch_skus in changed_skus_by_channel.items():
            ext_sync.extend(
                await propagate_channel_names_to_external_channel(
                    db=db,
                    raw_channel_code=ch_code,
                    skus=ch_skus,
                    branch_code=branch_code,
                    defer_menu_sync=True,
                )
            )

        return {
            "success": True,
            "event_id": event_id or None,
            "event_type": "CHANNEL_NAME_UPDATED",
            "channel_code": normalize_channel_code(channel_raw) if channel_raw.upper() != "ALL" else "ALL",
            "processed_count": updated_count,
            "reset_count": reset_count,
            "skipped_out_of_order": skipped_stale,
            "external_channel_sync": ext_sync,
            "message": f"Đã cập nhật {updated_count} tên sản phẩm theo kênh ({reset_count} reset về erpName) từ Poppies.",
        }

    async def _handle_promotion_webhook(
        self,
        db: AsyncSession,
        *,
        payload: Dict[str, Any],
        event_id: str,
        event_type: str,
        headers: Dict[str, str],
    ) -> Dict[str, Any]:
        """Handle real-time Poppies Outbox `PROMOTION_*` lifecycle webhooks idempotently."""
        ev_upper = event_type.strip().upper()
        if ev_upper not in _PROMO_WEBHOOK_TYPES:
            act_upper = str(payload.get("action") or "").strip().upper()
            if act_upper in _PROMO_WEBHOOK_TYPES:
                ev_upper = act_upper
            else:
                p_status = str(
                    payload.get("promo_status") or payload.get("status") or ""
                ).strip().lower()
                if p_status in ("paused", "inactive", "deactivated"):
                    ev_upper = "PROMOTION_DEACTIVATED"
                elif p_status in ("ended", "expired", "cancelled", "revoked"):
                    ev_upper = "PROMOTION_ENDED"
                else:
                    ev_upper = "PROMOTION_UPDATED"

        if event_id:
            db.add(
                WebhookAuditLog(
                    channel_code="POPPIES_ERP",
                    event_type=ev_upper,
                    idempotency_key=event_id,
                    headers=headers,
                    payload=payload,
                    response_status=200,
                )
            )
            try:
                await db.commit()
            except IntegrityError:
                await db.rollback()
                return {
                    "success": True,
                    "event_id": event_id,
                    "event_type": ev_upper,
                    "duplicate": True,
                    "processed_count": 0,
                    "message": f"Sự kiện {event_id} đã được xử lý đồng thời (Idempotent).",
                }

        from app.services.promotion_sync_service import promotion_sync_service

        promo_res = await promotion_sync_service.handle_promotion_webhook(
            db=db,
            event_type=ev_upper,
            payload=payload,
        )
        return {
            "event_id": event_id or None,
            "channel_code": "PROMOTIONS",
            "processed_count": 1 if promo_res.get("success") else 0,
            **promo_res,
        }

    async def _handle_kit_webhook(
        self,
        db: AsyncSession,
        payload: Dict[str, Any],
        event_id: str,
        event_type: str,
        incoming_ts_iso: str,
        headers: Dict[str, str],
    ) -> Dict[str, Any]:
        """
        Process Poppies ERP Kit/SO Outbox Webhook events:
        `KIT_SO_ISSUED`, `KIT_SO_RENEWED`, `KIT_CREATED`, `KIT_UPDATED`,
        `KIT_SO_SYNC_RETRY`, `KIT_COMPONENT_PRICE_CHANGED`.

        Guarantees:
        - Idempotency via `WebhookAuditLog` (with concurrent IntegrityError handling).
        - Out-of-order protection via `timestamp`.
        - Uses inline `kit_snapshot` when complete, or pulls `GET /api/v1/ump/kits/{kit_id}`
          (honoring SSRF-validated `kit_pull_url_ump`) on demand.
        - Supports batch `affected_skus` for `KIT_COMPONENT_PRICE_CHANGED` cascade notifications.
        - NEVER auto-publishes `281` (`SO`) clearance codes to marketplaces.
        """
        ev_upper = event_type.upper()
        kit_snapshot = payload.get("kit_snapshot")
        if not isinstance(kit_snapshot, dict):
            kit_snapshot = payload.get("kitSnapshot") if isinstance(payload.get("kitSnapshot"), dict) else None

        primary_kit_id = str(
            payload.get("kit_id")
            or payload.get("kitId")
            or payload.get("sku")
            or payload.get("skuCode")
            or (
                (kit_snapshot.get("kit_id") or kit_snapshot.get("kitId") or kit_snapshot.get("sku") or kit_snapshot.get("skuCode"))
                if isinstance(kit_snapshot, dict)
                else ""
            )
            or ""
        ).strip()
        kit_category = (
            payload.get("kit_category")
            or payload.get("kitCategory")
            or (
                (kit_snapshot.get("kit_category") or kit_snapshot.get("kitCategory"))
                if isinstance(kit_snapshot, dict)
                else None
            )
        )
        to_date = (
            payload.get("to_date")
            or payload.get("toDate")
            or (
                (kit_snapshot.get("to_date") or kit_snapshot.get("toDate"))
                if isinstance(kit_snapshot, dict)
                else None
            )
        )
        kit_pull_url = (
            payload.get("kit_pull_url_ump")
            or payload.get("kitPullUrlUmp")
            or payload.get("pull_url")
            or payload.get("pullUrl")
        )
        branch_code = str(
            payload.get("branch_code") or payload.get("branchCode") or payload.get("store_code") or "ALL"
        ).strip()

        raw_affected = payload.get("affected_skus") or payload.get("affectedSkus") or []
        target_kit_ids: List[str] = []
        if primary_kit_id:
            target_kit_ids.append(primary_kit_id)
        if isinstance(raw_affected, list):
            for raw_sku in raw_affected:
                s_val = str(raw_sku or "").strip()
                if s_val and s_val not in target_kit_ids:
                    if ev_upper == "KIT_COMPONENT_PRICE_CHANGED" or not primary_kit_id:
                        target_kit_ids.append(s_val)

        if not target_kit_ids:
            raise BadRequestError(f"Sự kiện {ev_upper} thiếu trường bắt buộc kit_id.")

        upsert_results: List[Dict[str, Any]] = []
        skus_to_propagate: List[str] = []
        seen_prop: set[str] = set()

        for idx_kid, kid in enumerate(target_kit_ids):
            use_inline = (kid == primary_kit_id) and isinstance(kit_snapshot, dict) and bool(kit_snapshot)
            raw_kit_data: Optional[Dict[str, Any]] = dict(kit_snapshot) if use_inline else None
            has_components_inline = bool(
                isinstance(raw_kit_data, dict)
                and any(
                    raw_kit_data.get(k)
                    for k in ("components", "kit_components", "kitComponents", "bom", "items", "component_sku", "componentSku")
                )
            )
            should_pull = (raw_kit_data is None) or (
                ev_upper in ("KIT_CREATED", "KIT_UPDATED", "KIT_SO_SYNC_RETRY", "KIT_COMPONENT_PRICE_CHANGED")
                and not has_components_inline
            )
            if should_pull:
                try:
                    pulled = await self.client.get_kit_by_id(
                        kid, pull_url=kit_pull_url if idx_kid == 0 and kid == primary_kit_id else None
                    )
                    if isinstance(pulled, dict) and pulled:
                        raw_kit_data = pulled
                except Exception as pull_ex:
                    if raw_kit_data is None:
                        # Fail-Closed: do NOT log WebhookAuditLog so Poppies Outbox retries cleanly
                        logger.warning(
                            f"Fail-Closed: không thể pull chi tiết Kit '{kid}' cho sự kiện {ev_upper}: {pull_ex}"
                        )
                        raise
                    logger.warning(
                        f"Pull chi tiết Kit '{kid}' thất bại ({pull_ex}); sử dụng inline kit_snapshot dự phòng."
                    )

            if raw_kit_data is None:
                raw_kit_data = {
                    "kit_id": kid,
                    "kit_category": kit_category if kid == primary_kit_id else None,
                    "to_date": to_date if kid == primary_kit_id else None,
                    "branch_code": None if branch_code.upper() == "ALL" else branch_code,
                }

            u_res = await poppies_kit_service.upsert_kit_from_snapshot(
                db=db,
                raw_kit=raw_kit_data,
                fallback_kit_id=kid,
                fallback_category=str(kit_category) if (kit_category and kid == primary_kit_id) else None,
                fallback_to_date=str(to_date) if (to_date and kid == primary_kit_id) else None,
                source_event_timestamp=incoming_ts_iso,
                event_id=event_id or None,
                event_type=ev_upper,
                recalculate_stock=True,
            )
            upsert_results.append(u_res)
            if not u_res.get("skipped_out_of_order"):
                if (not u_res.get("marketplace_blocked")) or bool(u_res.get("marketplace_deactivated")):
                    if kid not in seen_prop:
                        seen_prop.add(kid)
                        skus_to_propagate.append(kid)

        first_res = upsert_results[0]
        if all(r.get("skipped_out_of_order") for r in upsert_results):
            return {
                "success": True,
                "event_id": event_id or None,
                "event_type": ev_upper,
                "kit_id": primary_kit_id or target_kit_ids[0],
                "kit_category": first_res.get("kit_category"),
                "skipped_out_of_order": True,
                "processed_count": 0,
                "external_channel_sync": [],
                "message": f"Bỏ qua sự kiện Kit {ev_upper} cũ hơn trạng thái hiện tại (Out-of-Order Protection).",
            }

        if event_id:
            db.add(
                WebhookAuditLog(
                    channel_code="POPPIES_ERP",
                    event_type=ev_upper,
                    idempotency_key=event_id,
                    headers=headers,
                    payload=payload,
                    response_status=200,
                )
            )
        try:
            await db.commit()
        except IntegrityError:
            await db.rollback()
            return {
                "success": True,
                "event_id": event_id or None,
                "event_type": ev_upper,
                "kit_id": primary_kit_id or target_kit_ids[0],
                "duplicate": True,
                "processed_count": 0,
                "external_channel_sync": [],
                "message": f"Sự kiện {event_id} đã được xử lý đồng thời (Idempotent).",
            }

        # Outbound marketplace propagation:
        # - `282`/`283`/`284` (marketplace_blocked=False): propagate price/stock to marketplaces.
        # - `281` (`SO`) / `publishOnMarketplacesDefault=False`: NEVER auto-publish! Only push OOS
        #   if an accidental pre-existing marketplace mapping had to be deactivated.
        ext_sync: List[Dict[str, Any]] = []
        if skus_to_propagate:
            for ext_ch in PROPAGATED_EXTERNAL_CHANNELS:
                try:
                    ext_sync.extend(
                        await propagate_skus_to_external_channel(
                            db=db,
                            raw_channel_code=ext_ch,
                            skus=skus_to_propagate,
                            branch_code=branch_code,
                        )
                    )
                except Exception as ext_ex:
                    logger.warning(f"Kit webhook propagation to {ext_ch} failed for {skus_to_propagate}: {ext_ex}")
            try:
                from app.modules.haravan.inventory_sync_service import haravan_inventory_sync_service

                haravan_inventory_sync_service.schedule_debounced_skus(skus_to_propagate)
            except Exception:
                pass

        processed_ids = [r["kit_id"] for r in upsert_results if not r.get("skipped_out_of_order")]
        return {
            "success": True,
            "event_id": event_id or None,
            "event_type": ev_upper,
            "channel_code": "KITS",
            "processed_count": len(processed_ids),
            "kit_id": primary_kit_id or target_kit_ids[0],
            "kit_ids": processed_ids,
            "kit_category": first_res.get("kit_category"),
            "marketplace_blocked": bool(first_res.get("marketplace_blocked")),
            "marketplace_deactivated": bool(first_res.get("marketplace_deactivated")),
            "components_count": int(first_res.get("components_count", 0)),
            "stock_updated_stores": sum(int(r.get("stock_updated_stores", 0)) for r in upsert_results),
            "external_channel_sync": ext_sync,
            "message": (
                f"Đã xử lý sự kiện Kit {ev_upper} cho {len(processed_ids)} mã ({', '.join(processed_ids[:5])})"
                + (" [Chặn đăng bán sàn TMĐT]." if (len(processed_ids) == 1 and first_res.get("marketplace_blocked")) else ".")
            ),
        }

    async def process_price_change_webhook(
        self,
        db: AsyncSession,
        payload: Dict[str, Any],
        event_id_header: Optional[str] = None,
        headers: Optional[Dict[str, str]] = None,
    ) -> Dict[str, Any]:
        """
        Process Poppies ERP Outbox Webhook events:
        - `CHANNEL_PUBLISH_STATUS_CHANGED`
        - `CHANNEL_PRICING_STATUS_CHANGED`
        - `price_changed`

        Guarantees:
        1. Idempotency via `event_id` / `X-Event-Id` (`WebhookAuditLog`).
        2. Out-of-order protection via original `timestamp` comparison.
        3. Safe price updates: pure `price_changed` events NEVER overwrite `is_enabled` to False.
        """
        headers = redact_sensitive_headers(headers or {})
        event_id = str(
            event_id_header or payload.get("event_id") or payload.get("eventId") or ""
        ).strip()
        event_type = str(
            payload.get("event_type") or payload.get("event") or "price_changed"
        ).strip()
        channel_raw = str(
            payload.get("channel_code") or payload.get("channel") or "ALL"
        ).strip()
        branch_code = str(
            payload.get("branch_code") or payload.get("store_code") or "ALL"
        ).strip()
        affected_skus: List[str] = payload.get("affected_skus") or []
        incoming_ts = parse_iso_timestamp(payload.get("timestamp"))
        if incoming_ts is not None and (incoming_ts - datetime.now(timezone.utc)).total_seconds() > 60:
            raise BadRequestError("Timestamp webhook Poppies không hợp lệ (ở tương lai quá 60 giây).")
        incoming_ts_iso = (
            incoming_ts.isoformat()
            if incoming_ts
            else datetime.now(timezone.utc).isoformat()
        )

        # 1. Idempotency Check against WebhookAuditLog
        if event_id:
            dup_stmt = select(WebhookAuditLog).where(
                WebhookAuditLog.channel_code == "POPPIES_ERP",
                WebhookAuditLog.idempotency_key == event_id,
            )
            dup_res = await db.execute(dup_stmt)
            existing_audit = dup_res.scalar_one_or_none()
            if existing_audit is not None:
                return {
                    "success": True,
                    "event_id": event_id,
                    "duplicate": True,
                    "processed_count": 0,
                    "message": f"Sự kiện {event_id} đã được xử lý trước đó (Idempotent).",
                }

        is_promo_event = (
            event_type.upper() in _PROMO_WEBHOOK_TYPES
            or str(payload.get("event") or "").strip().lower() == "promotion_changed"
        )
        if is_promo_event:
            return await self._handle_promotion_webhook(
                db=db,
                payload=payload,
                event_id=event_id,
                event_type=event_type,
                headers=headers,
            )

        if event_type.upper() in KIT_WEBHOOK_TYPES:
            return await self._handle_kit_webhook(
                db=db,
                payload=payload,
                event_id=event_id,
                event_type=event_type,
                incoming_ts_iso=incoming_ts_iso,
                headers=headers,
            )

        poppies_channel_code = (
            "ALL" if channel_raw.upper() == "ALL" else normalize_channel_code(channel_raw)
        )
        is_conversion_event = event_type.upper() == "CONVERSION_RATE_UPDATED"
        is_channel_name_event = event_type.upper() == "CHANNEL_NAME_UPDATED"
        is_full_catalog = bool(
            payload.get("is_full_catalog", payload.get("isFullCatalog", False))
        )
        raw_conv_map = payload.get("conversion_rates")
        if not isinstance(raw_conv_map, dict):
            raw_conv_map = payload.get("conversionRates")
        conv_rates_map: Dict[str, Any] = raw_conv_map if isinstance(raw_conv_map, dict) else {}

        has_single_conv_rate = ("conversion_rate" in payload) or ("conversionRate" in payload)
        single_conv_rate = payload.get("conversion_rate", payload.get("conversionRate"))
        single_conv_source = (
            payload.get("conversion_rate_source") or payload.get("conversionRateSource")
        )

        clean_affected_skus = list(
            dict.fromkeys(str(s).strip() for s in affected_skus if str(s).strip())
        )
        if not clean_affected_skus and conv_rates_map:
            clean_affected_skus = list(
                dict.fromkeys(str(s).strip() for s in conv_rates_map.keys() if str(s).strip())
            )

        # Pull conversion rates from Poppies UMP API when a conversion event omits the map
        # (e.g. `is_full_catalog=True` or `len(affected_skus) > 200`).
        pulled_conv_map: Dict[str, Tuple[float, str]] = {}
        if (
            is_conversion_event
            and not conv_rates_map
            and not has_single_conv_rate
            and (is_full_catalog or clean_affected_skus)
        ):
            try:
                if len(clean_affected_skus) == 1 and not is_full_catalog:
                    one_res = await self.client.get_conversion_rate_by_sku(clean_affected_skus[0])
                    if isinstance(one_res, dict):
                        r_val = one_res.get("conversionRate", one_res.get("conversion_rate"))
                        r_src = str(
                            one_res.get("conversionRateSource")
                            or one_res.get("conversion_rate_source")
                            or "DEFAULT"
                        ).strip().upper()[:32] or "DEFAULT"
                        if r_val is not None:
                            pulled_conv_map[clean_affected_skus[0]] = (
                                normalize_conversion_rate(r_val),
                                r_src,
                            )
                else:
                    pull_skus = None if (is_full_catalog or len(clean_affected_skus) > 200) else clean_affected_skus
                    batch_res = await self.client.get_conversion_rates(
                        skus=pull_skus,
                        limit=1000,
                    )
                    items = batch_res.get("items") or batch_res.get("conversion_rates") or []
                    if isinstance(items, list):
                        for row in items:
                            if not isinstance(row, dict):
                                continue
                            s_code = str(row.get("sku") or row.get("skuCode") or "").strip()
                            if not s_code:
                                continue
                            r_val = row.get("conversionRate", row.get("conversion_rate"))
                            r_src = str(
                                row.get("conversionRateSource")
                                or row.get("conversion_rate_source")
                                or "DEFAULT"
                            ).strip().upper()[:32] or "DEFAULT"
                            if r_val is not None:
                                pulled_conv_map[s_code] = (
                                    normalize_conversion_rate(r_val),
                                    r_src,
                                )
                        if is_full_catalog and not clean_affected_skus:
                            clean_affected_skus = list(pulled_conv_map.keys())
            except Exception as conv_ex:
                logger.warning(
                    f"Fail-Closed: không thể pull conversion-rates từ Poppies UMP ({conv_ex})"
                )

        # 2. Handle Channel-Level Policy Change (`CHANNEL_PRICING_STATUS_CHANGED`, Section 6.1)
        if event_type.upper() == "CHANNEL_PRICING_STATUS_CHANGED" and poppies_channel_code != "ALL":
            channel = await self._get_or_create_channel(db, poppies_channel_code)
            cfg = dict(channel.config or {})
            prev_ts = parse_iso_timestamp(cfg.get("source_event_timestamp"))
            if incoming_ts and prev_ts and incoming_ts < prev_ts:
                return {
                    "success": True,
                    "event_id": event_id or None,
                    "channel_code": poppies_channel_code,
                    "skipped_out_of_order": True,
                    "processed_count": 0,
                    "message": "Bỏ qua sự kiện cũ hơn trạng thái hiện tại (Out-of-Order Protection).",
                }

            if "is_active" in payload or "isActive" in payload:
                channel.is_active = bool(
                    payload.get("is_active", payload.get("isActive"))
                )
            if "has_partner_pricing" in payload or "hasPartnerPricing" in payload:
                hpp = bool(
                    payload.get("has_partner_pricing", payload.get("hasPartnerPricing"))
                )
                cfg["has_partner_pricing"] = hpp
                cfg["inherited_from"] = None if hpp else "STORE"
            cfg["source_event_timestamp"] = incoming_ts_iso
            channel.config = cfg
            _safe_flag_modified(channel, "config")

            if event_id:
                db.add(
                    WebhookAuditLog(
                        channel_code="POPPIES_ERP",
                        event_type=event_type,
                        idempotency_key=event_id,
                        headers=headers,
                        payload=payload,
                        response_status=200,
                    )
                )
            try:
                await db.commit()
            except IntegrityError:
                await db.rollback()
                logger.warning(
                    f"Concurrent channel webhook conflict resolved via rollback for event_id={event_id} channel={poppies_channel_code}"
                )
                return {
                    "success": True,
                    "event_id": event_id or None,
                    "duplicate": True,
                    "channel_code": poppies_channel_code,
                    "processed_count": 0,
                    "external_channel_sync": [],
                    "message": f"Sự kiện {event_id} đã được xử lý đồng thời (Idempotent).",
                }
            ext_sync = await propagate_channel_menu_to_external_channel(
                db=db,
                raw_channel_code=poppies_channel_code,
                branch_code=branch_code,
            )
            return {
                "success": True,
                "event_id": event_id or None,
                "channel_code": poppies_channel_code,
                "processed_count": 1,
                "external_channel_sync": ext_sync,
                "message": f"Đã cập nhật cấu hình kênh {poppies_channel_code} từ Poppies.",
            }

        # 2a. Handle Bilingual Channel Custom Product Name updates (`CHANNEL_NAME_UPDATED`)
        if is_channel_name_event:
            return await self._handle_channel_name_updated_webhook(
                db=db,
                payload=payload,
                event_id=event_id,
                event_type=event_type,
                channel_raw=channel_raw,
                branch_code=branch_code,
                clean_affected_skus=clean_affected_skus,
                is_full_catalog=is_full_catalog,
                incoming_ts=incoming_ts,
                incoming_ts_iso=incoming_ts_iso,
                headers=headers,
            )

        has_conv_payload = is_conversion_event or bool(conv_rates_map) or has_single_conv_rate or bool(pulled_conv_map)

        if not clean_affected_skus or (poppies_channel_code == "ALL" and not has_conv_payload):
            if event_id:
                db.add(
                    WebhookAuditLog(
                        channel_code="POPPIES_ERP",
                        event_type=event_type,
                        idempotency_key=event_id,
                        headers=headers,
                        payload=payload,
                        response_status=200,
                    )
                )
                try:
                    await db.commit()
                except IntegrityError:
                    await db.rollback()
                    return {
                        "success": True,
                        "event_id": event_id,
                        "duplicate": True,
                        "processed_count": 0,
                        "external_channel_sync": [],
                        "message": f"Sự kiện {event_id} đã được xử lý đồng thời (Idempotent).",
                    }
            return {
                "success": True,
                "event_id": event_id or None,
                "processed_count": 0,
                "message": "Không có SKU cụ thể cần cập nhật.",
            }

        # 2b. Handle `CONVERSION_RATE_UPDATED` (or conversion-rate-only update on channel=ALL)
        if is_conversion_event or poppies_channel_code == "ALL":
            updated_count = 0
            propagated_skus: List[str] = []
            for idx in range(0, len(clean_affected_skus), 1000):
                sku_chunk = clean_affected_skus[idx : idx + 1000]
                prod_res = await db.execute(select(Product).where(Product.sku.in_(sku_chunk)))
                for prod in prod_res.scalars().all():
                    sku_k = str(prod.sku)
                    raw_rate: Any = None
                    raw_src: Optional[str] = None
                    has_rate = False
                    if sku_k in conv_rates_map:
                        entry = conv_rates_map[sku_k]
                        if isinstance(entry, dict):
                            raw_rate = entry.get("conversion_rate", entry.get("conversionRate"))
                            raw_src = entry.get("conversion_rate_source") or entry.get("conversionRateSource")
                        else:
                            raw_rate = entry
                            raw_src = single_conv_source
                        has_rate = True
                    elif sku_k in pulled_conv_map:
                        raw_rate, raw_src = pulled_conv_map[sku_k]
                        has_rate = True
                    elif has_single_conv_rate and (len(clean_affected_skus) == 1 or is_conversion_event):
                        raw_rate = single_conv_rate
                        raw_src = single_conv_source
                        has_rate = True

                    if not has_rate:
                        continue

                    new_rate = normalize_conversion_rate(raw_rate)
                    new_src = (
                        str(raw_src or getattr(prod, "conversion_rate_source", None) or "DEFAULT")
                        .strip()
                        .upper()[:32]
                        or "DEFAULT"
                    )
                    cur_rate = normalize_conversion_rate(getattr(prod, "conversion_rate", 1.0))
                    cur_src = getattr(prod, "conversion_rate_source", "DEFAULT") or "DEFAULT"
                    if abs(cur_rate - new_rate) >= 0.0001 or cur_src != new_src:
                        prod.conversion_rate = new_rate
                        prod.conversion_rate_source = new_src
                    updated_count += 1
                    propagated_skus.append(sku_k)

            if event_id:
                db.add(
                    WebhookAuditLog(
                        channel_code="POPPIES_ERP",
                        event_type=event_type,
                        idempotency_key=event_id,
                        headers=headers,
                        payload=payload,
                        response_status=200,
                    )
                )
            try:
                await db.commit()
            except IntegrityError:
                await db.rollback()
                logger.warning(
                    f"Concurrent conversion webhook conflict resolved via rollback for event_id={event_id}"
                )
                return {
                    "success": True,
                    "event_id": event_id or None,
                    "duplicate": True,
                    "processed_count": 0,
                    "external_channel_sync": [],
                    "message": f"Sự kiện {event_id} đã được xử lý đồng thời (Idempotent).",
                }

            ext_sync: List[Dict[str, Any]] = []
            if propagated_skus:
                try:
                    from app.modules.haravan.inventory_sync_service import haravan_inventory_sync_service

                    haravan_inventory_sync_service.schedule_debounced_skus(propagated_skus)
                except Exception:
                    pass
                target_channels = (
                    ("GRAB", "SHOPEEFOOD", "SHOPEEMART")
                    if poppies_channel_code == "ALL"
                    else (poppies_channel_code,)
                )
                for ch_target in target_channels:
                    if len(propagated_skus) > 200:
                        ext_sync.extend(
                            await propagate_channel_menu_to_external_channel(
                                db=db, raw_channel_code=ch_target, branch_code=branch_code
                            )
                        )
                    else:
                        ext_sync.extend(
                            await propagate_skus_to_external_channel(
                                db=db,
                                raw_channel_code=ch_target,
                                skus=propagated_skus,
                                branch_code=branch_code,
                            )
                        )

            return {
                "success": True,
                "event_id": event_id or None,
                "channel_code": poppies_channel_code,
                "processed_count": updated_count,
                "skipped_out_of_order": 0,
                "external_channel_sync": ext_sync,
                "message": f"Đã cập nhật tỉ lệ quy đổi cho {updated_count} SKU từ webhook Poppies.",
            }

        # 3. Handle SKU-Level Publish Status or Price Update
        channel = await self._get_or_create_channel(db, poppies_channel_code)
        has_explicit_pub = ("is_published" in payload) or ("isPublished" in payload)
        explicit_pub_val: Optional[bool] = (
            bool(payload.get("is_published", payload.get("isPublished")))
            if has_explicit_pub
            else None
        )
        inline_prices: Dict[str, Any] = (
            payload.get("prices") if isinstance(payload.get("prices"), dict) else {}
        )
        has_inline_price_payload = bool(inline_prices) or (payload.get("effective_price") is not None)

        updated_count = 0
        skipped_stale = 0
        propagated_skus: List[str] = []
        haravan_hook_skus: List[str] = []

        for sku in clean_affected_skus:
            prod_stmt = select(Product).where(Product.sku == sku)
            prod_res = await db.execute(prod_stmt)
            prod = prod_res.scalar_one_or_none()
            if not prod:
                continue

            map_stmt = select(ChannelProductMapping).where(
                ChannelProductMapping.product_id == prod.id,
                ChannelProductMapping.channel_id == channel.id,
            )
            map_res = await db.execute(map_stmt)
            mapping = map_res.scalar_one_or_none()

            # Out-of-order protection per SKU+channel
            if mapping and mapping.channel_sync_payload and incoming_ts:
                prev_ts = parse_iso_timestamp(
                    mapping.channel_sync_payload.get("source_event_timestamp")
                )
                if prev_ts and incoming_ts < prev_ts:
                    skipped_stale += 1
                    continue

            prev_enabled = bool(mapping.is_enabled) if mapping is not None else bool(prod.is_active)
            prev_price = float(mapping.custom_price) if (mapping is not None and mapping.custom_price is not None) else None

            # Resolve publish status safely (NEVER default to False on pure price_changed!)
            target_enabled = prev_enabled
            if explicit_pub_val is not None:
                target_enabled = explicit_pub_val

            # Resolve updated custom price if provided inline or via Fail-Closed SKU pull
            target_price = prev_price
            if sku in inline_prices and inline_prices[sku] is not None:
                target_price = float(inline_prices[sku])
            elif payload.get("effective_price") is not None and len(clean_affected_skus) == 1:
                target_price = float(payload["effective_price"])
            elif event_type.upper() != "CHANNEL_PUBLISH_STATUS_CHANGED":
                try:
                    now_mono = time.monotonic()
                    cached_entry = _SKU_REMOTE_CACHE.get(sku)
                    if cached_entry and (now_mono - cached_entry[0]) < _SKU_REMOTE_CACHE_TTL_SEC:
                        remote_item = cached_entry[1]
                    else:
                        remote_item = await self.client.get_sku(sku)
                        if isinstance(remote_item, dict):
                            if len(_SKU_REMOTE_CACHE) > 500:
                                _SKU_REMOTE_CACHE.clear()
                            _SKU_REMOTE_CACHE[sku] = (now_mono, remote_item)

                    if isinstance(remote_item, dict):
                        rem_pricing = remote_item.get("pricing") or {}
                        base_vat = rem_pricing.get("baseSalePriceVat") or rem_pricing.get("baseNetSalePrice")
                        if base_vat is not None and float(base_vat) > 0:
                            new_base = float(base_vat)
                            if abs(float(prod.base_price or 0.0) - new_base) >= 0.01:
                                prod.base_price = new_base
                        for ch_entry in rem_pricing.get("channels") or []:
                            ch_c = normalize_channel_code(ch_entry.get("channelCode"))
                            if ch_c == poppies_channel_code:
                                if ch_entry.get("listedPrice") is not None:
                                    target_price = float(ch_entry["listedPrice"])
                                if "isPublished" in ch_entry and explicit_pub_val is None:
                                    target_enabled = bool(ch_entry["isPublished"])
                                break
                except Exception as pull_ex:
                    logger.warning(
                        f"Fail-Closed: giữ nguyên giá & trạng thái hiện tại cho SKU {sku} ({pull_ex})"
                    )

            sync_meta = dict(mapping.channel_sync_payload or {}) if mapping else {}
            sync_meta.update({
                "webhook_sync": payload,
                "event_id": event_id or None,
                "source_event_timestamp": incoming_ts_iso,
                "timestamp": datetime.now(timezone.utc).isoformat(),
            })

            was_new_mapping = mapping is None
            price_changed = (
                (prev_price is None and target_price is not None)
                or (prev_price is not None and target_price is not None and abs(prev_price - target_price) >= 0.01)
            )
            enabled_changed = target_enabled != prev_enabled

            if not mapping:
                mapping = ChannelProductMapping(
                    product_id=prod.id,
                    channel_id=channel.id,
                    custom_price=target_price,
                    is_enabled=target_enabled,
                    channel_sync_payload=sync_meta,
                )
                db.add(mapping)
            else:
                mapping.is_enabled = target_enabled
                if target_price is not None:
                    mapping.custom_price = target_price
                mapping.channel_sync_payload = sync_meta
                _safe_flag_modified(mapping, "channel_sync_payload")

            # Apply conversion_rate if provided in `conversion_rates` map or single `conversion_rate`
            conv_changed = False
            raw_conv_val: Any = None
            raw_conv_src: Optional[str] = None
            has_conv_for_sku = False
            if sku in conv_rates_map:
                c_entry = conv_rates_map[sku]
                if isinstance(c_entry, dict):
                    raw_conv_val = c_entry.get("conversion_rate", c_entry.get("conversionRate"))
                    raw_conv_src = c_entry.get("conversion_rate_source") or c_entry.get("conversionRateSource")
                else:
                    raw_conv_val = c_entry
                    raw_conv_src = single_conv_source
                has_conv_for_sku = True
            elif has_single_conv_rate and len(clean_affected_skus) == 1:
                raw_conv_val = single_conv_rate
                raw_conv_src = single_conv_source
                has_conv_for_sku = True

            if has_conv_for_sku:
                new_conv_rate = normalize_conversion_rate(raw_conv_val)
                new_conv_src = (
                    str(raw_conv_src or getattr(prod, "conversion_rate_source", None) or "DEFAULT")
                    .strip()
                    .upper()[:32]
                    or "DEFAULT"
                )
                cur_conv_rate = normalize_conversion_rate(getattr(prod, "conversion_rate", 1.0))
                cur_conv_src = getattr(prod, "conversion_rate_source", "DEFAULT") or "DEFAULT"
                if abs(cur_conv_rate - new_conv_rate) >= 0.0001 or cur_conv_src != new_conv_src:
                    prod.conversion_rate = new_conv_rate
                    prod.conversion_rate_source = new_conv_src
                    conv_changed = True

            updated_count += 1
            if (
                was_new_mapping
                or price_changed
                or enabled_changed
                or conv_changed
                or has_explicit_pub
                or has_inline_price_payload
            ):
                propagated_skus.append(str(prod.sku))
            if (
                conv_changed
                or (poppies_channel_code == "WEB" and (was_new_mapping or enabled_changed or has_explicit_pub))
            ):
                haravan_hook_skus.append(str(prod.sku))

        if event_id:
            db.add(
                WebhookAuditLog(
                    channel_code="POPPIES_ERP",
                    event_type=event_type,
                    idempotency_key=event_id,
                    headers=headers,
                    payload=payload,
                    response_status=200,
                )
            )

        try:
            await db.commit()
        except IntegrityError:
            await db.rollback()
            logger.warning(
                f"Concurrent webhook upsert conflict resolved via rollback for event_id={event_id} channel={poppies_channel_code}"
            )
            return {
                "success": True,
                "event_id": event_id or None,
                "duplicate": True,
                "channel_code": poppies_channel_code,
                "processed_count": 0,
                "skipped_out_of_order": skipped_stale,
                "external_channel_sync": [],
                "message": f"Sự kiện {event_id} đã được xử lý đồng thời (Idempotent).",
            }

        if haravan_hook_skus:
            try:
                from app.modules.haravan.inventory_sync_service import haravan_inventory_sync_service

                haravan_inventory_sync_service.schedule_debounced_skus(haravan_hook_skus)
            except Exception:
                pass

        ext_sync = (
            await propagate_skus_to_external_channel(
                db=db,
                raw_channel_code=poppies_channel_code,
                skus=propagated_skus,
                branch_code=branch_code,
            )
            if propagated_skus
            else []
        )

        return {
            "success": True,
            "event_id": event_id or None,
            "channel_code": poppies_channel_code,
            "processed_count": updated_count,
            "skipped_out_of_order": skipped_stale,
            "external_channel_sync": ext_sync,
            "message": f"Đã cập nhật {updated_count} SKU trên kênh {poppies_channel_code} từ webhook Poppies.",
        }
