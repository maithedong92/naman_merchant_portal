import asyncio
from datetime import datetime, timezone, timedelta
import hashlib
import hmac
import ipaddress
import json
import logging
import os
from pathlib import Path
import random
import re
import socket
import time
from typing import Any, Dict, List, Optional, Tuple
from urllib.parse import quote, urlparse, urlunparse
import httpx

from app.core.config import get_settings
from app.core.crypto import decrypt_secret, encrypt_secret, write_restricted_json
from app.modules.shopeemart.schemas import (
    ShopeeMartAuthUrlResponse,
    ShopeeMartConnectionStatus,
    ShopeeMartTokenResponse,
)

logger = logging.getLogger("naman_portal.modules.shopeemart.service")
settings = get_settings()

TOKEN_STORE_PATH = Path("data/shopeemart_tokens.json")
CREDENTIALS_STORE_PATH = Path("data/shopeemart_credentials.json")
MAX_IMAGE_DOWNLOAD_BYTES = 15 * 1024 * 1024  # 15 MB
TOKEN_REFRESH_ADVISORY_LOCK_KEY = 20261123
OUTLET_LISTING_LIMIT_COOLDOWN_SECONDS = 6 * 3600


def _redact_url_secrets(text: str) -> str:
    """Mask sensitive query parameters such as access_token and sign in URLs or error text."""
    if not text:
        return text
    return re.sub(
        r"(\b(?:access_token|sign)=)[^&\s'\"]+",
        r"\1[REDACTED]",
        str(text),
        flags=re.IGNORECASE,
    )


class ShopeeMartAPIError(RuntimeError):
    """Shopee Open Platform v2 business error preserving batch per-item failure details."""

    def __init__(
        self,
        message: str,
        *,
        error_code: str = "",
        api_message: str = "",
        fail_error: Optional[str] = None,
        fail_message: Optional[str] = None,
        raw_response: Optional[Dict[str, Any]] = None,
    ) -> None:
        super().__init__(message)
        self.error_code = error_code
        self.api_message = api_message
        self.fail_error = fail_error
        self.fail_message = fail_message
        self.raw_response = raw_response


class ShopeeMartShipPrecheckError(RuntimeError):
    """Raised when pre-flight validation prevents calling v2.logistics.ship_order."""

    def __init__(self, message: str, *, reason_code: str = "not_ready") -> None:
        super().__init__(message)
        self.reason_code = reason_code


class ShopeeMartHTTPError(RuntimeError):
    """Typed HTTP/transport error preserving HTTP status code and original httpx cause."""

    def __init__(
        self,
        message: str,
        *,
        status_code: Optional[int] = None,
        original_exc: Optional[Exception] = None,
    ) -> None:
        super().__init__(message)
        self.status_code = status_code
        self.original_exc = original_exc


SHOPEE_ALREADY_SHIPPED_ORDER_STATUSES = {
    "PROCESSED",
    "SHIPPED",
    "TO_CONFIRM_RECEIVE",
    "COMPLETED",
}
SHOPEE_NON_SHIPPABLE_ORDER_STATUSES = {
    "UNPAID",
    "CANCELLED",
    "IN_CANCEL",
    "TO_RETURN",
}
SHOPEE_ARRANGED_PACKAGE_LOGISTICS_STATUSES = {
    "LOGISTICS_REQUEST_CREATED",
    "LOGISTICS_PICKUP_DONE",
    "LOGISTICS_PICKUP_RETRY",
    "LOGISTICS_READY",
    "LOGISTICS_DELIVERY_DONE",
}
SHOPEE_TRANSIENT_SHIP_ERROR_CODES = {
    "error_server",
    "error_network",
    "error_timeout",
    "error_system",
    "error_rate_limit",
    "common.error_system_busy",
    "common.error_rate_limit",
}
_ICT_TZ = timezone(timedelta(hours=7))


def _extract_batch_fail_detail(payload: Dict[str, Any]) -> Tuple[Optional[str], Optional[str]]:
    """Extract the first per-order (fail_error, fail_message) from Shopee batch result_list/failure_list."""
    if not isinstance(payload, dict):
        return None, None
    resp_data = payload.get("response")
    if not isinstance(resp_data, dict):
        return None, None
    for list_key in ("result_list", "failure_list"):
        items = resp_data.get(list_key)
        if not isinstance(items, list):
            continue
        for item in items:
            if not isinstance(item, dict):
                continue
            fail_err = str(item.get("fail_error") or "").strip() or None
            fail_msg = str(item.get("fail_message") or item.get("failed_reason") or "").strip() or None
            if fail_err or fail_msg:
                return fail_err, fail_msg
    return None, None


def _format_awb_failure_reason(
    fail_error: Optional[str],
    fail_message: Optional[str],
    fallback: Optional[str] = None,
) -> str:
    """Format Shopee AWB rejection code/message into concise Vietnamese without trailing period."""
    code = str(fail_error or "").strip()
    msg = _redact_url_secrets(str(fail_message or "").strip())
    fallback_clean = _redact_url_secrets(str(fallback or "").strip()).rstrip(".")
    combined = f"{code} {msg} {fallback_clean}".lower()

    if (
        "package_can_not_print" in combined
        or "parcel has been shipped" in combined
        or "already shipped" in combined
        or "already been shipped" in combined
    ):
        return "Đơn hàng đã bàn giao tài xế nên Shopee không cho tạo mới PDF vận đơn gốc"
    if "order_status" in combined and any(k in combined for k in ("not allow", "invalid", "cancel")):
        return "Trạng thái đơn hàng hiện tại trên Shopee không cho phép tạo PDF vận đơn gốc"
    if "package_not_found" in combined:
        return "Không tìm thấy kiện hàng trên hệ thống Shopee để tạo vận đơn gốc"
    if "tracking_number" in combined and any(k in combined for k in ("not ready", "empty", "not found")):
        return "Shopee chưa cấp xong mã vận đơn nên chưa thể tạo PDF vận đơn gốc"
    if "shipping_document_should_print_first" in combined:
        return "Đơn hàng chưa từng được tạo lệnh in vận đơn gốc trên Shopee trước đó"

    if code and msg and code.lower() != msg.lower():
        return f"Shopee từ chối tạo vận đơn ({code}): {msg}".rstrip(".")
    if code:
        return f"Shopee từ chối tạo vận đơn ({code})".rstrip(".")
    if msg:
        return f"Shopee từ chối tạo vận đơn: {msg}".rstrip(".")
    return fallback_clean or "Shopee không cấp được file PDF vận đơn gốc"


class ShopeeMartClient:
    """
    Production-grade HTTP Client for ShopeeMart / Shopee Open Platform API v2.
    Implements:
    - HMAC-SHA256 signing for Public APIs, Shop APIs, and Push Webhook Verification.
    - Automatic OAuth 2.0 lifecycle: Code exchange, Persistent token storage across workers, Proactive refresh.
    - Full Mart & Outlet shop operations: Stock batch update, Ship order, Cancel order.
    - Graceful fallback to sandbox/simulation mode when credentials are not configured.
    """

    @staticmethod
    def _sanitize_shop_id(val: Optional[Any]) -> str:
        """Return clean numeric shop_id string, ignoring placeholders like 'your_shopee_shop_id'."""
        if val is None:
            return ""
        s = str(val).strip()
        if not s or s.startswith("your_") or not s.isdigit():
            return ""
        return s

    def __init__(self):
        self.base_url = settings.SHOPEEMART_BASE_URL.rstrip("/")
        self.partner_id = settings.SHOPEEMART_PARTNER_ID
        self.partner_key = settings.SHOPEEMART_PARTNER_KEY
        self.default_shop_id = self._sanitize_shop_id(settings.SHOPEEMART_SHOP_ID)
        self.mart_shop_id: str = ""
        # Token cache format: {shop_id: {"access_token": str, "refresh_token": str, "expires_at": float}}
        self._token_cache: Dict[str, Dict[str, Any]] = {}
        self._outlet_listing_limit_until: Dict[int, float] = {}
        self._ship_metrics: Dict[str, Any] = {}
        self._http_client: Optional[httpx.AsyncClient] = None
        self._load_credentials()
        self._load_token_cache()

    def _ensure_today_ship_metrics(self) -> Dict[str, Any]:
        today_ict = datetime.now(_ICT_TZ).strftime("%Y-%m-%d")
        if self._ship_metrics.get("date_ict") != today_ict:
            self._ship_metrics = {
                "date_ict": today_ict,
                "attempted": 0,
                "succeeded": 0,
                "failed": 0,
                "skipped_already_shipped": 0,
                "skipped_not_ready": 0,
                "skipped_param_invalid": 0,
                "recent_errors": [],
            }
        return self._ship_metrics

    def record_ship_order_metric(self, event: str, order_sn: str = "", detail: str = "") -> Dict[str, Any]:
        """Track daily ICT success rate & pre-flight skips for v2.logistics.ship_order compliance."""
        m = self._ensure_today_ship_metrics()
        if event == "succeeded":
            m["attempted"] += 1
            m["succeeded"] += 1
        elif event == "failed":
            m["attempted"] += 1
            m["failed"] += 1
            if detail:
                recent = list(m.get("recent_errors") or [])
                recent.append({
                    "at": datetime.now(timezone.utc).isoformat(),
                    "order_sn": order_sn,
                    "detail": str(detail)[:240],
                })
                m["recent_errors"] = recent[-10:]
        elif event in ("skipped_already_shipped", "skipped_not_ready", "skipped_param_invalid"):
            m[event] = int(m.get(event, 0)) + 1

        attempted = int(m["attempted"])
        succeeded = int(m["succeeded"])
        rate_pct = round((succeeded / attempted) * 100.0, 2) if attempted > 0 else 100.0
        logger.info(
            "[SHOPEEMART_SHIP_ORDER_METRIC] event=%s order_sn=%s date_ict=%s "
            "succeeded=%d/%d (%.2f%%) skipped_already=%d skipped_not_ready=%d skipped_param=%d%s",
            event,
            order_sn,
            m["date_ict"],
            succeeded,
            attempted,
            rate_pct,
            m["skipped_already_shipped"],
            m["skipped_not_ready"],
            m["skipped_param_invalid"],
            f" detail={str(detail)[:160]}" if detail else "",
        )
        return self.get_ship_order_metrics()

    def get_ship_order_metrics(self) -> Dict[str, Any]:
        """Return today's ICT v2.logistics.ship_order call & pre-flight compliance statistics."""
        m = self._ensure_today_ship_metrics()
        attempted = int(m["attempted"])
        succeeded = int(m["succeeded"])
        failed = int(m["failed"])
        skipped_total = (
            int(m["skipped_already_shipped"])
            + int(m["skipped_not_ready"])
            + int(m["skipped_param_invalid"])
        )
        return {
            **m,
            "skipped_total": skipped_total,
            "success_rate_pct": round((succeeded / attempted) * 100.0, 2) if attempted > 0 else 100.0,
            "failed": failed,
        }

    def is_outlet_listing_limit_active(self, outlet_shop_id: int) -> bool:
        """Return True while auto-publish to an outlet shop is cooled down after MPSKU limit."""
        sid = int(outlet_shop_id)
        until = float(self._outlet_listing_limit_until.get(sid, 0.0) or 0.0)
        if until <= time.time():
            self._outlet_listing_limit_until.pop(sid, None)
            return False
        return True

    def clear_outlet_listing_limit_cooldown(self, outlet_shop_id: Optional[int] = None) -> None:
        """Clear outlet MPSKU listing limit cooldown for one outlet or all outlets."""
        if outlet_shop_id is None:
            self._outlet_listing_limit_until.clear()
        else:
            self._outlet_listing_limit_until.pop(int(outlet_shop_id), None)

    def get_mart_shop_id(self) -> str:
        """Return configured Shopee Mart shop ID, falling back to default_shop_id."""
        return self.mart_shop_id or self.default_shop_id

    def _get_http_client(self) -> httpx.AsyncClient:
        if self._http_client is None or self._http_client.is_closed:
            self._http_client = httpx.AsyncClient(timeout=15.0)
        return self._http_client

    async def close(self) -> None:
        if self._http_client is not None and not self._http_client.is_closed:
            await self._http_client.aclose()
            self._http_client = None

    @staticmethod
    def _encrypt_token_entry(entry: Dict[str, Any]) -> Dict[str, Any]:
        """Encrypt access_token and refresh_token inside a shop token cache dictionary."""
        out = dict(entry)
        for field in ("access_token", "refresh_token"):
            if out.get(field):
                out[field] = encrypt_secret(str(out[field]))
        return out

    @staticmethod
    def _decrypt_token_entry(entry: Dict[str, Any]) -> Dict[str, Any]:
        """Decrypt access_token and refresh_token inside a shop token cache dictionary."""
        out = dict(entry)
        for field in ("access_token", "refresh_token"):
            if out.get(field):
                out[field] = decrypt_secret(str(out[field]))
        return out

    def _load_credentials(self):
        """Load dynamically updated Live credentials across workers if saved on disk."""
        try:
            if CREDENTIALS_STORE_PATH.exists():
                raw = CREDENTIALS_STORE_PATH.read_text(encoding="utf-8")
                data = json.loads(raw)
                if isinstance(data, dict):
                    if data.get("partner_id"):
                        self.partner_id = str(data["partner_id"]).strip()
                    if data.get("partner_key"):
                        self.partner_key = decrypt_secret(str(data["partner_key"]).strip())
                    clean_sid = self._sanitize_shop_id(data.get("shop_id"))
                    if clean_sid:
                        self.default_shop_id = clean_sid
                    if data.get("base_url"):
                        self.base_url = str(data["base_url"]).rstrip("/")
        except Exception as ex:
            logger.debug(f"Could not load ShopeeMart credentials store: {type(ex).__name__}")

    def save_credentials(
        self,
        partner_id: str,
        partner_key: str,
        shop_id: Optional[str] = None,
        base_url: Optional[str] = None,
    ):
        """Persist Live Partner ID, Partner Key, and Shop ID across all worker processes."""
        self.partner_id = str(partner_id).strip()
        self.partner_key = str(partner_key).strip()
        clean_sid = self._sanitize_shop_id(shop_id)
        if clean_sid:
            self.default_shop_id = clean_sid
        if base_url:
            self.base_url = str(base_url).rstrip("/")

        payload = {
            "partner_id": self.partner_id,
            "partner_key": encrypt_secret(self.partner_key),
            "shop_id": self.default_shop_id,
            "base_url": self.base_url,
            "updated_at_iso": datetime.now(timezone.utc).isoformat(),
        }
        try:
            write_restricted_json(CREDENTIALS_STORE_PATH, payload)
        except Exception as ex:
            logger.warning(f"Failed to persist ShopeeMart credentials to disk: {type(ex).__name__}")

    @property
    def is_configured(self) -> bool:
        """True if real Shopee Open Platform credentials are configured."""
        self._load_credentials()
        if not self.partner_id or not self.partner_key:
            return False
        pid_str = str(self.partner_id).strip()
        pkey_str = str(self.partner_key).strip()
        if pid_str.startswith("your_") or not pid_str.isdigit() or pkey_str.startswith("your_"):
            return False
        return True

    # ==========================================================================
    # 1. Signature Algorithms (Shopee Open API v2 Standard)
    # ==========================================================================

    def generate_public_sign(self, path: str, timestamp: int) -> str:
        """
        Shopee Public API Signature (used for token auth endpoints):
        base_string = f"{partner_id}{path}{timestamp}"
        """
        if not self.partner_key:
            return "mock_public_signature"
        base_string = f"{self.partner_id}{path}{timestamp}"
        return hmac.new(
            self.partner_key.encode("utf-8"),
            base_string.encode("utf-8"),
            hashlib.sha256
        ).hexdigest()

    def generate_shop_sign(
        self,
        path: str,
        timestamp: int,
        access_token: str = "",
        shop_id: Optional[str] = None
    ) -> str:
        """
        Shopee Shop API Signature (used for product, inventory, and order endpoints):
        base_string = f"{partner_id}{path}{timestamp}{access_token}{shop_id}"
        """
        if not self.partner_key:
            return "mock_shop_signature"
        target_shop = shop_id if shop_id is not None else (self.default_shop_id or "")
        base_string = f"{self.partner_id}{path}{timestamp}{access_token}{target_shop}"
        return hmac.new(
            self.partner_key.encode("utf-8"),
            base_string.encode("utf-8"),
            hashlib.sha256
        ).hexdigest()

    def verify_webhook_signature(
        self,
        webhook_url: str,
        raw_body: bytes,
        signature: Optional[str]
    ) -> bool:
        """
        Verify incoming push notification signature from Shopee Open Platform.
        Shopee calculates signature: HMAC-SHA256(partner_key, f"{webhook_url}|{raw_body_utf8}")
        """
        if not self.is_configured:
            logger.warning("ShopeeMart webhook rejected: ShopeeMart credentials not configured (fail-closed).")
            return False

        if not signature:
            logger.warning("ShopeeMart webhook received without Authorization signature header.")
            return False

        try:
            body_str = raw_body.decode("utf-8")
            base_string = f"{webhook_url}|{body_str}"
            expected_sign = hmac.new(
                self.partner_key.encode("utf-8"),
                base_string.encode("utf-8"),
                hashlib.sha256
            ).hexdigest()
            is_valid = hmac.compare_digest(expected_sign.lower(), signature.lower())
            if not is_valid:
                logger.error("ShopeeMart webhook signature verification failed.")
            return is_valid
        except Exception as ex:
            logger.error(f"Error during ShopeeMart webhook signature verification: {ex}")
            return False

    # ==========================================================================
    # 2. OAuth 2.0 Authorization & Token Lifecycle
    # ==========================================================================

    def get_authorization_url(self, redirect_url: str) -> ShopeeMartAuthUrlResponse:
        """
        Generate the Shopee Shop Authorization URL for the merchant admin to grant access.
        Endpoint: /api/v2/shop/auth_partner
        """
        self._load_credentials()
        timestamp = int(time.time())
        path = "/api/v2/shop/auth_partner"
        sign = self.generate_public_sign(path, timestamp)

        encoded_redirect = quote(redirect_url, safe="")
        auth_url = (
            f"{self.base_url}{path}?"
            f"partner_id={self.partner_id}&"
            f"timestamp={timestamp}&"
            f"sign={sign}&"
            f"redirect={encoded_redirect}"
        )
        return ShopeeMartAuthUrlResponse(
            auth_url=auth_url,
            partner_id=str(self.partner_id or "SANDBOX"),
            redirect_url=redirect_url
        )

    async def exchange_code_for_token(
        self,
        code: str,
        shop_id: Optional[str] = None,
        main_account_id: Optional[str] = None,
    ) -> ShopeeMartTokenResponse:
        """
        Exchange one-time authorization code for permanent Shopee access & refresh tokens.
        Supports both single-shop (`shop_id`) and multi-shop Main Account (`main_account_id` -> `shop_id_list`).
        Endpoint: POST /api/v2/auth/token/get
        """
        clean_shop_id = self._sanitize_shop_id(shop_id)
        raw_main = str(main_account_id or "").strip()
        clean_main_id = raw_main if raw_main.isdigit() else ""

        if not self.is_configured:
            fallback_sid = str(clean_shop_id or clean_main_id or shop_id or self.default_shop_id or "").strip()
            mock_resp = ShopeeMartTokenResponse(
                access_token="mock_shopee_access_token_sandbox",
                refresh_token="mock_shopee_refresh_token_sandbox",
                expire_in=14400,
                shop_id=int(fallback_sid) if fallback_sid.isdigit() else None,
                authorized_shop_ids=[fallback_sid] if fallback_sid else [],
            )
            if fallback_sid:
                self._save_token_cache(fallback_sid, mock_resp.access_token, mock_resp.refresh_token, mock_resp.expire_in)
            return mock_resp

        if not clean_shop_id and not clean_main_id:
            raise ValueError("shop_id hoặc main_account_id là bắt buộc để đổi mã OAuth ShopeeMart.")

        timestamp = int(time.time())
        path = "/api/v2/auth/token/get"
        sign = self.generate_public_sign(path, timestamp)

        query_params = {
            "partner_id": self.partner_id,
            "timestamp": timestamp,
            "sign": sign,
        }
        body: Dict[str, Any] = {
            "code": code,
            "partner_id": int(self.partner_id),
        }
        if clean_shop_id:
            body["shop_id"] = int(clean_shop_id)
        elif clean_main_id:
            body["main_account_id"] = int(clean_main_id)

        client = self._get_http_client()
        resp = await client.post(f"{self.base_url}{path}", params=query_params, json=body, timeout=15.0)
        data = resp.json()

        if resp.status_code != 200 or data.get("error"):
            err_code = str(data.get("error") or "")
            err_msg = _redact_url_secrets(str(data.get("message") or "Failed to exchange Shopee auth code"))
            logger.error(f"Shopee token exchange error: error={err_code}, message={err_msg}")
            raise RuntimeError(f"ShopeeMart OAuth Error: {err_msg}")

        access_token = str(data.get("access_token") or "")
        refresh_token = str(data.get("refresh_token") or "")
        expire_in = int(data.get("expire_in", 14400))

        authorized_shop_ids: List[str] = []
        raw_shop_list = data.get("shop_id_list") or []
        if isinstance(raw_shop_list, list):
            for sid in raw_shop_list:
                cs = self._sanitize_shop_id(sid)
                if cs and cs not in authorized_shop_ids:
                    authorized_shop_ids.append(cs)
        resp_shop_id = self._sanitize_shop_id(data.get("shop_id"))
        if resp_shop_id and resp_shop_id not in authorized_shop_ids:
            authorized_shop_ids.insert(0, resp_shop_id)
        if clean_shop_id and clean_shop_id not in authorized_shop_ids:
            authorized_shop_ids.insert(0, clean_shop_id)

        if not authorized_shop_ids and clean_main_id:
            authorized_shop_ids = [clean_main_id]

        primary_sid = authorized_shop_ids[0] if authorized_shop_ids else ""
        for sid in authorized_shop_ids:
            self._save_token_cache(sid, access_token, refresh_token, expire_in)
        await self._persist_tokens_to_db(default_shop_id=clean_shop_id or primary_sid or None)

        return ShopeeMartTokenResponse(
            access_token=access_token,
            refresh_token=refresh_token,
            expire_in=expire_in,
            shop_id=int(primary_sid) if primary_sid.isdigit() else None,
            authorized_shop_ids=authorized_shop_ids,
        )

    async def _do_refresh_access_token_locked(
        self,
        shop_id: Optional[str] = None,
        min_remaining_seconds: float = 300.0,
    ) -> ShopeeMartTokenResponse:
        """Execute Shopee OAuth refresh under advisory lock after re-hydrating latest DB tokens."""
        await self.hydrate_from_db()

        target_shop = self._pick_best_shop_id(shop_id)
        if not target_shop:
            raise ValueError("Shop ID is required to refresh ShopeeMart token.")
        cached = self._token_cache.get(target_shop)

        if not cached or not cached.get("refresh_token"):
            raise ValueError(f"No refresh_token found in cache for ShopeeMart shop {target_shop}")

        # Another worker may have already rotated & persisted a fresh token while we waited
        now = time.time()
        exp_ts = float(cached.get("expires_at") or 0)
        skip_threshold = max(300.0, float(min_remaining_seconds or 300.0))
        if not cached.get("unlinked") and cached.get("access_token") and exp_ts > (now + skip_threshold):
            return ShopeeMartTokenResponse(
                access_token=str(cached["access_token"]),
                refresh_token=str(cached.get("refresh_token") or ""),
                expire_in=max(1, int(exp_ts - now)),
                shop_id=int(target_shop) if target_shop.isdigit() else None,
            )

        attempted_refresh_token = str(cached["refresh_token"])
        timestamp = int(time.time())
        path = "/api/v2/auth/access_token/get"
        sign = self.generate_public_sign(path, timestamp)

        query_params = {
            "partner_id": self.partner_id,
            "timestamp": timestamp,
            "sign": sign,
        }
        body = {
            "refresh_token": attempted_refresh_token,
            "shop_id": int(target_shop),
            "partner_id": int(self.partner_id),
        }

        client = self._get_http_client()
        resp = await client.post(f"{self.base_url}{path}", params=query_params, json=body, timeout=15.0)
        data = resp.json()

        if resp.status_code != 200 or data.get("error"):
            err_code = str(data.get("error") or "")
            err_msg = _redact_url_secrets(str(data.get("message") or ""))
            logger.error(f"Shopee refresh token error (shop={target_shop}): error={err_code}, message={err_msg}")
            if err_code == "shop_no_linked" or "no linked" in err_msg.lower():
                self._mark_shop_unlinked(target_shop)
                await self._persist_tokens_to_db()
            elif "refresh_token" in err_code.lower() or "refresh_token" in err_msg.lower():
                await self.hydrate_from_db()
                latest = self._token_cache.get(target_shop) or {}
                latest_exp = float(latest.get("expires_at") or 0)
                if (
                    not latest.get("unlinked")
                    and latest.get("access_token")
                    and latest.get("refresh_token")
                    and latest.get("refresh_token") != attempted_refresh_token
                    and latest_exp > (time.time() + 60)
                ):
                    return ShopeeMartTokenResponse(
                        access_token=str(latest["access_token"]),
                        refresh_token=str(latest["refresh_token"]),
                        expire_in=max(1, int(latest_exp - time.time())),
                        shop_id=int(target_shop) if target_shop.isdigit() else None,
                    )
                cached["refresh_token"] = ""
                cached["expires_at"] = 0
                self._write_token_cache_file()
                await self._persist_tokens_to_db()
            raise RuntimeError(f"ShopeeMart Token Refresh Error [{err_code}]: {err_msg}")

        access_token = data.get("access_token", "")
        refresh_token = data.get("refresh_token", attempted_refresh_token)
        expire_in = int(data.get("expire_in", 14400))

        self._save_token_cache(target_shop, access_token, refresh_token, expire_in)
        await self._persist_tokens_to_db(default_shop_id=self.default_shop_id or target_shop)

        return ShopeeMartTokenResponse(
            access_token=access_token,
            refresh_token=refresh_token,
            expire_in=expire_in,
            shop_id=int(target_shop)
        )

    async def refresh_access_token(
        self,
        shop_id: Optional[str] = None,
        min_remaining_seconds: float = 300.0,
    ) -> ShopeeMartTokenResponse:
        """
        Proactively refresh an expiring Shopee access token using its refresh token.
        Endpoint: POST /api/v2/auth/access_token/get
        Uses a PostgreSQL advisory lock so concurrent Uvicorn workers cannot burn rotating refresh_tokens.
        """
        self._load_token_cache()

        if not self.is_configured:
            target_shop = self._pick_best_shop_id(shop_id)
            if not target_shop:
                raise ValueError("Shop ID is required to refresh ShopeeMart token.")
            # Sandbox simulation
            mock_resp = ShopeeMartTokenResponse(
                access_token="mock_refreshed_access_token_sandbox",
                refresh_token="mock_refreshed_refresh_token_sandbox",
                expire_in=14400,
                shop_id=int(target_shop) if target_shop.isdigit() else None
            )
            self._save_token_cache(target_shop, mock_resp.access_token, mock_resp.refresh_token, mock_resp.expire_in)
            return mock_resp

        try:
            from app.core.database import AsyncSessionLocal, pg_advisory_lock

            async with AsyncSessionLocal() as lock_session:
                async with pg_advisory_lock(
                    TOKEN_REFRESH_ADVISORY_LOCK_KEY, lock_session, blocking=True
                ):
                    return await self._do_refresh_access_token_locked(
                        shop_id=shop_id,
                        min_remaining_seconds=min_remaining_seconds,
                    )
        except Exception as lock_ex:
            # Re-raise Shopee/config errors directly; fall back only if DB lock layer itself failed
            if isinstance(lock_ex, (ValueError, RuntimeError)):
                raise
            logger.debug(f"Proceeding without PostgreSQL advisory lock during Shopee token refresh: {lock_ex}")
            return await self._do_refresh_access_token_locked(
                shop_id=shop_id,
                min_remaining_seconds=min_remaining_seconds,
            )

    def _is_valid_live_entry(self, entry: Any) -> bool:
        if not isinstance(entry, dict) or entry.get("unlinked"):
            return False
        tok = str(entry.get("access_token") or "")
        if tok.startswith("mock_"):
            return False
        return True

    def _active_token_shops(self) -> List[str]:
        """Return shop_ids in _token_cache that are not marked unlinked, preferring default_shop_id first."""
        candidates: List[Tuple[int, float, str]] = []
        clean_default = self._sanitize_shop_id(self.default_shop_id)
        for sid, info in self._token_cache.items():
            if not self._is_valid_live_entry(info):
                continue
            clean_sid = self._sanitize_shop_id(sid)
            if not clean_sid:
                continue
            is_def = 1 if (clean_default and clean_sid == clean_default) else 0
            exp = float(info.get("expires_at") or 0.0)
            candidates.append((is_def, exp, clean_sid))
        candidates.sort(key=lambda t: (t[0], t[1]), reverse=True)
        return [c[2] for c in candidates]

    def _pick_best_shop_id(self, requested_shop_id: Optional[str] = None) -> str:
        """
        Resolve the effective Shopee shop_id.
        - In Sandbox mode: preserves raw requested_shop_id (e.g. '10001').
        - In Live mode: if requested_shop_id is an internal branch code (e.g. '10001') or placeholder
          not present in authorized shop_tokens, resolves to default_shop_id / active authorized shop.
        """
        if not self.is_configured:
            return str(requested_shop_id or self.default_shop_id or "")

        req_clean = self._sanitize_shop_id(requested_shop_id)
        if req_clean and req_clean in self._token_cache:
            entry = self._token_cache.get(req_clean)
            if self._is_valid_live_entry(entry):
                return req_clean

        active_shops = self._active_token_shops()
        if active_shops:
            return active_shops[0]

        return req_clean or self._sanitize_shop_id(self.default_shop_id)

    def _mark_shop_unlinked(self, shop_id: str) -> None:
        sid = str(shop_id).strip()
        entry = self._token_cache.get(sid)
        if isinstance(entry, dict):
            entry["unlinked"] = True
            self._write_token_cache_file()

    async def hydrate_from_db(self, db: Optional[Any] = None) -> None:
        """
        Hydrate ShopeeMart OAuth tokens and default_shop_id from PostgreSQL Channel.config
        so tokens survive container rebuilds and stay synchronized across workers.
        """
        if not self.is_configured:
            return
        self._load_credentials()
        self._load_token_cache()

        async def _load_with_session(session: Any) -> bool:
            from sqlalchemy import select
            from app.models.channel import Channel

            stmt = select(Channel).where(Channel.code.in_(["SHOPEEMART", "SHOPEE_MART"]))
            res = await session.execute(stmt)
            scalars = res.scalars() if hasattr(res, "scalars") else None
            channels = scalars.all() if (scalars and hasattr(scalars, "all")) else []
            changed = False
            for ch in channels:
                cfg = getattr(ch, "config", None)
                if not isinstance(cfg, dict):
                    continue
                db_def_shop = self._sanitize_shop_id(cfg.get("default_shop_id"))
                if db_def_shop and not self.default_shop_id:
                    self.default_shop_id = db_def_shop
                elif db_def_shop and cfg.get("shop_tokens", {}).get(db_def_shop):
                    self.default_shop_id = db_def_shop
                db_mart_shop = self._sanitize_shop_id(cfg.get("mart_shop_id"))
                if db_mart_shop:
                    self.mart_shop_id = db_mart_shop

                shop_tokens = cfg.get("shop_tokens")
                if isinstance(shop_tokens, dict):
                    for sid, tok_info in shop_tokens.items():
                        clean_sid = self._sanitize_shop_id(sid)
                        if not clean_sid or not isinstance(tok_info, dict):
                            continue
                        try:
                            decrypted_info = self._decrypt_token_entry(tok_info)
                        except Exception as dec_ex:
                            logger.warning(f"Could not decrypt DB token for shop {clean_sid}: {type(dec_ex).__name__}")
                            continue
                        existing = self._token_cache.get(clean_sid)
                        new_exp = float(decrypted_info.get("expires_at") or 0.0)
                        old_exp = float(existing.get("expires_at") or 0.0) if isinstance(existing, dict) else -1.0
                        if existing is None or new_exp > old_exp:
                            self._token_cache[clean_sid] = decrypted_info
                            changed = True
            return changed

        try:
            if db is not None:
                changed = await _load_with_session(db)
            else:
                from app.core.database import AsyncSessionLocal
                async with AsyncSessionLocal() as session:
                    changed = await _load_with_session(session)
            if changed:
                self._write_token_cache_file()
        except Exception as ex:
            logger.debug(f"Could not hydrate ShopeeMart tokens from PostgreSQL: {type(ex).__name__}")

    async def _persist_tokens_to_db(self, default_shop_id: Optional[str] = None) -> None:
        """Persist rotated Shopee OAuth tokens (encrypted at rest) back to PostgreSQL Channel.config."""
        if not self.is_configured:
            return
        try:
            from sqlalchemy import select
            from sqlalchemy.orm.attributes import flag_modified
            from app.core.database import AsyncSessionLocal
            from app.models.channel import Channel

            async with AsyncSessionLocal() as session:
                stmt = select(Channel).where(Channel.code.in_(["SHOPEEMART", "SHOPEE_MART"]))
                res = await session.execute(stmt)
                ch = res.scalars().first()
                if ch is not None and isinstance(getattr(ch, "config", None), (dict, type(None))):
                    cfg = dict(ch.config or {})
                    merged_tokens = dict(cfg.get("shop_tokens") or {})
                    for sid, info in self._token_cache.items():
                        if isinstance(info, dict):
                            merged_tokens[str(sid)] = self._encrypt_token_entry(info)
                    cfg["shop_tokens"] = merged_tokens
                    clean_def = self._sanitize_shop_id(default_shop_id or self.default_shop_id)
                    if clean_def:
                        cfg["default_shop_id"] = clean_def
                    clean_mart = self._sanitize_shop_id(self.mart_shop_id)
                    if clean_mart:
                        cfg["mart_shop_id"] = clean_mart
                    ch.config = cfg
                    flag_modified(ch, "config")
                    await session.commit()
        except Exception as ex:
            logger.debug(f"Could not persist ShopeeMart tokens to PostgreSQL: {type(ex).__name__}")

    async def resolve_shop_and_token(
        self,
        shop_id: Optional[str] = None,
        db: Optional[Any] = None,
    ) -> Tuple[str, str]:
        """
        Resolve (effective_shop_id, valid_access_token) as an atomic pair so the
        Shopee HMAC signature and query string ALWAYS match the token's shop_id.
        """
        self._load_credentials()
        self._load_token_cache()

        if not self.is_configured:
            target_shop = str(shop_id if shop_id is not None else (self.default_shop_id or ""))
            cached = self._token_cache.get(target_shop) if target_shop else None
            tok = cached.get("access_token", "mock_shopeemart_access_token") if cached else "mock_shopeemart_access_token"
            return target_shop, tok

        req_clean = self._sanitize_shop_id(shop_id)
        if not self._active_token_shops() or (req_clean and req_clean not in self._token_cache):
            await self.hydrate_from_db(db=db)

        candidates = self._active_token_shops()
        if req_clean and req_clean in candidates:
            ordered_shops = [req_clean] + [s for s in candidates if s != req_clean]
        else:
            ordered_shops = candidates

        now = time.time()
        last_error: Optional[Exception] = None

        for candidate_shop in ordered_shops:
            cached = self._token_cache.get(candidate_shop)
            if not isinstance(cached, dict) or cached.get("unlinked"):
                continue

            if cached.get("access_token") and float(cached.get("expires_at") or 0) > (now + 300):
                return candidate_shop, str(cached["access_token"])

            if cached.get("refresh_token"):
                try:
                    refreshed = await self.refresh_access_token(candidate_shop)
                    return candidate_shop, refreshed.access_token
                except Exception as ex:
                    last_error = ex
                    logger.warning(f"Could not refresh Shopee token for shop {candidate_shop}: {ex}")
                    if cached.get("unlinked"):
                        continue

            if cached.get("access_token") and float(cached.get("expires_at") or 0) > now:
                return candidate_shop, str(cached["access_token"])

        detail = f" Chi tiết: {last_error}" if last_error else ""
        raise RuntimeError(
            "ShopeeMart chưa có phiên ủy quyền OAuth hợp lệ hoặc Access/Refresh Token đã hết hạn. "
            f"Vui lòng cấp quyền lại gian hàng Shopee tại Quản Trị Đa Kênh.{detail}"
        )

    async def get_valid_access_token(self, shop_id: Optional[str] = None) -> str:
        """Return a valid cached access token, automatically refreshing if close to expiry."""
        _, token = await self.resolve_shop_and_token(shop_id=shop_id)
        return token

    def _load_token_cache(self):
        """Load persistent Shopee OAuth tokens from disk so all workers share state."""
        try:
            if TOKEN_STORE_PATH.exists():
                raw = TOKEN_STORE_PATH.read_text(encoding="utf-8")
                data = json.loads(raw)
                if isinstance(data, dict):
                    for sid, info in data.items():
                        if isinstance(info, dict):
                            try:
                                dec_info = self._decrypt_token_entry(info)
                            except Exception as dec_ex:
                                logger.warning(f"Could not decrypt cached token for shop {sid}: {type(dec_ex).__name__}")
                                continue
                            existing = self._token_cache.get(sid)
                            if existing is None or float(dec_info.get("expires_at") or 0) >= float(existing.get("expires_at") or 0):
                                self._token_cache[sid] = dec_info
        except Exception as ex:
            logger.debug(f"Could not load ShopeeMart token store: {type(ex).__name__}")

    def _write_token_cache_file(self):
        try:
            encrypted_cache = {
                str(sid): self._encrypt_token_entry(info)
                for sid, info in self._token_cache.items()
                if isinstance(info, dict)
            }
            write_restricted_json(TOKEN_STORE_PATH, encrypted_cache)
        except Exception as ex:
            logger.warning(f"Failed to persist ShopeeMart token store to disk: {type(ex).__name__}")

    def _save_token_cache(self, shop_id: str, access_token: str, refresh_token: str, expire_in: int):
        """Helper to cache token with TTL in memory and persist to disk across workers."""
        self._load_token_cache()
        self._token_cache[str(shop_id)] = {
            "access_token": access_token,
            "refresh_token": refresh_token,
            "expires_at": time.time() + expire_in,
            "expires_at_iso": (datetime.now(timezone.utc) + timedelta(seconds=expire_in)).isoformat(),
            "updated_at_iso": datetime.now(timezone.utc).isoformat(),
            "unlinked": False,
        }
        self._write_token_cache_file()

    # ==========================================================================
    # 3. Core API Execution Engine
    # ==========================================================================

    @staticmethod
    def _is_auth_token_error(status_code: int, err_code: str = "", err_msg: str = "") -> bool:
        if status_code in (401, 403):
            combined = f"{err_code} {err_msg}".lower()
            if "access_token" in combined or "acceess_token" in combined or "error_auth" in combined:
                return True
        if err_code.lower() in ("error_auth", "invalid_acceess_token", "invalid_access_token"):
            return True
        return False

    async def call_api(
        self,
        method: str,
        path: str,
        shop_id: Optional[str] = None,
        body: Optional[Dict[str, Any]] = None,
        params: Optional[Dict[str, Any]] = None,
        require_token: bool = True
    ) -> Dict[str, Any]:
        """Send signed authenticated request to Shopee Open Platform API v2."""
        if not self.is_configured:
            target_shop = str(shop_id if shop_id is not None else (self.default_shop_id or ""))
            logger.info(f"ShopeeMart API simulated [{method}] {path} (Sandbox mode)")
            return {
                "error": "",
                "message": "sandbox_mode_success",
                "response": {
                    "method": method,
                    "path": path,
                    "shop_id": target_shop,
                    "simulated": True
                }
            }

        access_token = ""
        if require_token:
            target_shop, access_token = await self.resolve_shop_and_token(shop_id)
        else:
            target_shop = self._pick_best_shop_id(shop_id)

        full_url = f"{self.base_url}{path}"

        def _build_query_params(ts: int, tok: str, sid: str) -> Dict[str, Any]:
            qp: Dict[str, Any] = {
                "partner_id": self.partner_id or "SANDBOX",
                "timestamp": ts,
                "sign": self.generate_shop_sign(path, ts, tok, sid),
            }
            if tok:
                qp["access_token"] = tok
            if sid:
                qp["shop_id"] = sid
            if params:
                qp.update(params)
            return qp

        client = self._get_http_client()
        for attempt in range(2):
            try:
                timestamp = int(time.time())
                query_params = _build_query_params(timestamp, access_token, target_shop)
                resp = await client.request(
                    method=method,
                    url=full_url,
                    params=query_params,
                    json=body,
                )
                err_json: Dict[str, Any] = {}
                try:
                    parsed = resp.json()
                    if isinstance(parsed, dict):
                        err_json = parsed
                except Exception:
                    pass

                err_code = str(err_json.get("error") or "")
                err_msg = str(err_json.get("message") or err_code or resp.text)

                if (
                    attempt == 0
                    and require_token
                    and target_shop
                    and self._is_auth_token_error(resp.status_code, err_code, err_msg)
                ):
                    logger.warning(
                        f"ShopeeMart token rejected at {path} (shop={target_shop}); refreshing token and retrying once..."
                    )
                    await self.hydrate_from_db()
                    latest_cached = self._token_cache.get(target_shop) or {}
                    if latest_cached.get("access_token") and latest_cached.get("access_token") != access_token:
                        access_token = str(latest_cached["access_token"])
                    else:
                        refreshed = await self.refresh_access_token(target_shop)
                        access_token = refreshed.access_token
                    continue

                if resp.status_code >= 400:
                    safe_text = _redact_url_secrets(resp.text)
                    safe_err_msg = _redact_url_secrets(err_msg)
                    if (
                        attempt == 0
                        and method.upper() == "GET"
                        and resp.status_code in (429, 500, 502, 503, 504)
                    ):
                        logger.warning(
                            f"ShopeeMart transient HTTP {resp.status_code} at {path}; retrying GET once..."
                        )
                        await asyncio.sleep(0.5 + random.uniform(0.05, 0.35))
                        continue
                    logger.error(f"ShopeeMart API HTTP {resp.status_code} at {path}: {safe_text}")
                    raise ShopeeMartHTTPError(
                        f"ShopeeMart API Error {resp.status_code} [{path}]: {safe_err_msg}",
                        status_code=resp.status_code,
                    )

                if err_code:
                    safe_err_msg = _redact_url_secrets(err_msg)
                    fail_error, fail_message = _extract_batch_fail_detail(err_json)
                    safe_fail_msg = _redact_url_secrets(fail_message) if fail_message else None
                    if fail_error or safe_fail_msg:
                        detail_code = fail_error or err_code
                        detail_msg = safe_fail_msg or safe_err_msg
                        logger.error(
                            f"ShopeeMart API returned error at {path}: {err_code} ({detail_code}) - {detail_msg}"
                        )
                        raise ShopeeMartAPIError(
                            f"ShopeeMart Error [{detail_code}]: {detail_msg}",
                            error_code=err_code,
                            api_message=safe_err_msg,
                            fail_error=fail_error,
                            fail_message=safe_fail_msg,
                            raw_response=err_json,
                        )
                    logger.error(f"ShopeeMart API returned error at {path}: {err_code} - {safe_err_msg}")
                    raise ShopeeMartAPIError(
                        f"ShopeeMart Error [{err_code}]: {safe_err_msg}",
                        error_code=err_code,
                        api_message=safe_err_msg,
                        raw_response=err_json,
                    )
                return err_json
            except Exception as ex:
                safe_ex = _redact_url_secrets(str(ex))
                if (
                    attempt == 0
                    and method.upper() == "GET"
                    and isinstance(
                        ex,
                        (
                            httpx.ConnectError,
                            httpx.TimeoutException,
                            httpx.NetworkError,
                            httpx.RemoteProtocolError,
                        ),
                    )
                ):
                    logger.warning(f"ShopeeMart transient network error at {path}: {safe_ex}; retrying once...")
                    await asyncio.sleep(0.5 + random.uniform(0.05, 0.35))
                    continue
                logger.error(f"ShopeeMart HTTP Exception at {path}: {safe_ex}")
                if isinstance(ex, httpx.HTTPError):
                    raise ShopeeMartHTTPError(
                        f"ShopeeMart HTTP Exception [{path}]: {safe_ex}",
                        original_exc=ex,
                    ) from None
                raise
        raise RuntimeError(f"ShopeeMart API failed after retry [{path}]")

    # ==========================================================================
    # 4. Domain-Specific Business APIs (Mart & Outlet)
    # ==========================================================================

    async def get_order_detail(self, order_sn: str, shop_id: Optional[str] = None) -> Dict[str, Any]:
        """
        Fetch full details of an order from Shopee.
        Endpoint: GET /api/v2/order/get_order_detail
        """
        return await self.call_api(
            method="GET",
            path="/api/v2/order/get_order_detail",
            shop_id=shop_id,
            params={
                "order_sn_list": order_sn,
                "response_optional_fields": (
                    "recipient_address,item_list,total_amount,buyer_user,"
                    "cancel_reason,shipping_carrier,cod,package_list"
                ),
            }
        )

    async def get_shipping_parameter(
        self,
        order_sn: str,
        shop_id: Optional[str] = None,
        package_number: Optional[str] = None,
    ) -> Dict[str, Any]:
        """
        Query required logistics parameters (pickup address/time_slot vs dropoff) before shipping an order.
        Endpoint: GET /api/v2/logistics/get_shipping_parameter
        """
        params: Dict[str, Any] = {"order_sn": order_sn}
        if package_number:
            params["package_number"] = str(package_number).strip()
        return await self.call_api(
            method="GET",
            path="/api/v2/logistics/get_shipping_parameter",
            shop_id=shop_id,
            params=params,
        )

    @staticmethod
    def _is_transient_ship_error(exc: Exception) -> bool:
        transient_httpx = (
            httpx.ConnectError,
            httpx.TimeoutException,
            httpx.NetworkError,
            httpx.RemoteProtocolError,
        )
        if isinstance(exc, transient_httpx):
            return True
        if isinstance(exc, ShopeeMartHTTPError):
            return bool(
                exc.status_code in {429, 500, 502, 503, 504}
                or (exc.original_exc is not None and isinstance(exc.original_exc, transient_httpx))
            )
        if isinstance(exc, ShopeeMartAPIError):
            code = str(exc.error_code or "").strip().lower()
            return code in SHOPEE_TRANSIENT_SHIP_ERROR_CODES
        msg_lower = str(exc).lower()
        return any(
            tok in msg_lower
            for tok in (
                "timed out",
                "timeout",
                "connection reset",
                "connecterror",
                "server disconnected",
                "api error 429",
                "api error 500",
                "api error 502",
                "api error 503",
                "api error 504",
                "http 429",
                "http 500",
                "http 502",
                "http 503",
                "http 504",
                "502 bad gateway",
                "503 service unavailable",
                "504 gateway timeout",
            )
        )

    @staticmethod
    def _extract_valid_pickup_time_id(addr: Dict[str, Any]) -> Optional[Any]:
        time_slots = addr.get("time_slot_list") or []
        for slot in time_slots:
            if not isinstance(slot, dict):
                continue
            tid = slot.get("pickup_time_id")
            if tid is not None and str(tid).strip() != "":
                return tid
        return None

    def _build_pickup_payload(
        self,
        order_sn: str,
        required_pickup: set,
        address_list: List[Any],
    ) -> Tuple[Optional[Dict[str, Any]], Optional[str]]:
        if "tracking_no" in required_pickup or "tracking_number" in required_pickup:
            return None, f"Đơn {order_sn} yêu cầu pickup.tracking_no thủ công — bỏ qua gọi ship_order tự động."
        unknown_pickup = sorted(required_pickup - {"address_id", "pickup_time_id"})
        if unknown_pickup:
            return None, (
                f"Đơn {order_sn} yêu cầu tham số pickup chưa hỗ trợ tự động "
                f"({', '.join(unknown_pickup)}) — bỏ qua gọi ship_order tự động."
            )
        valid_addrs = [a for a in address_list if isinstance(a, dict)]
        require_slot = "pickup_time_id" in required_pickup

        def _addr_rank(item: Tuple[int, Dict[str, Any]]) -> Tuple[int, int, int]:
            idx, addr = item
            flags = set(addr.get("address_flag") or [])
            has_id = addr.get("address_id") is not None
            has_slot = self._extract_valid_pickup_time_id(addr) is not None
            # Only prioritize time_slot availability when Shopee actually requires pickup_time_id
            slot_tier = (0 if has_slot else 2) if require_slot else 0
            if "pickup_address" in flags:
                flag_tier = 0
            elif "default_address" in flags:
                flag_tier = 1
            else:
                flag_tier = 2
            id_tier = 0 if has_id else 1
            return (id_tier, slot_tier, flag_tier * 1000 + idx)

        pickup_payload: Dict[str, Any] = {}
        if valid_addrs:
            _, chosen_addr = min(enumerate(valid_addrs), key=_addr_rank)
            if chosen_addr.get("address_id") is not None:
                pickup_payload["address_id"] = chosen_addr["address_id"]
            if require_slot or not required_pickup:
                chosen_slot = self._extract_valid_pickup_time_id(chosen_addr)
                if chosen_slot is not None:
                    pickup_payload["pickup_time_id"] = chosen_slot

        if "address_id" in required_pickup and "address_id" not in pickup_payload:
            return None, f"Đơn {order_sn} yêu cầu pickup.address_id nhưng get_shipping_parameter không trả về address_list hợp lệ."
        if "pickup_time_id" in required_pickup and "pickup_time_id" not in pickup_payload:
            return None, f"Đơn {order_sn} yêu cầu pickup.pickup_time_id nhưng không có khung giờ lấy hàng khả dụng."
        return pickup_payload, None

    @staticmethod
    def _build_dropoff_payload(
        order_sn: str,
        required_dropoff: set,
        dropoff_info: Dict[str, Any],
    ) -> Tuple[Optional[Dict[str, Any]], Optional[str]]:
        if "tracking_no" in required_dropoff or "tracking_number" in required_dropoff:
            return None, f"Đơn {order_sn} yêu cầu dropoff.tracking_no thủ công — bỏ qua gọi ship_order tự động."
        if "sender_real_name" in required_dropoff:
            return None, f"Đơn {order_sn} yêu cầu dropoff.sender_real_name thủ công — bỏ qua gọi ship_order tự động."
        unknown_dropoff = sorted(required_dropoff - {"branch_id", "slug"})
        if unknown_dropoff:
            return None, (
                f"Đơn {order_sn} yêu cầu tham số dropoff chưa hỗ trợ tự động "
                f"({', '.join(unknown_dropoff)}) — bỏ qua gọi ship_order tự động."
            )
        dropoff_payload: Dict[str, Any] = {}
        if "branch_id" in required_dropoff:
            branch_list = dropoff_info.get("branch_list") or []
            chosen_branch = next(
                (b.get("branch_id") for b in branch_list if isinstance(b, dict) and b.get("branch_id") is not None),
                None,
            )
            if chosen_branch is None:
                return None, f"Đơn {order_sn} yêu cầu dropoff.branch_id nhưng không có branch_list khả dụng."
            dropoff_payload["branch_id"] = chosen_branch
        if "slug" in required_dropoff:
            slug_list = dropoff_info.get("slug_list") or []
            chosen_slug = next(
                (str(s.get("slug")).strip() for s in slug_list if isinstance(s, dict) and str(s.get("slug") or "").strip()),
                None,
            )
            if not chosen_slug:
                return None, f"Đơn {order_sn} yêu cầu dropoff.slug nhưng không có slug_list khả dụng."
            dropoff_payload["slug"] = chosen_slug
        return dropoff_payload, None

    async def ship_order(
        self,
        order_sn: str,
        shop_id: Optional[str] = None,
        package_number: Optional[str] = None,
    ) -> Dict[str, Any]:
        """
        Notify Shopee that goods are packed and ready for carrier pickup (Ready to ship).
        Strictly validates v2.logistics.get_shipping_parameter before invoking v2.logistics.ship_order
        (never blindly falls back to empty dropoff when parameter lookup fails), supports pickup->dropoff
        fallback when both are advertised in info_needed, and retries only transient network/server errors
        after verifying the target order/package status on Shopee.
        Endpoint: POST /api/v2/logistics/ship_order
        """
        ship_body: Dict[str, Any] = {"order_sn": order_sn}
        clean_pkg_no = str(package_number).strip() if package_number else None
        if clean_pkg_no:
            ship_body["package_number"] = clean_pkg_no

        try:
            param_resp = await self.get_shipping_parameter(
                order_sn=order_sn,
                shop_id=shop_id,
                package_number=clean_pkg_no,
            )
        except Exception as ex:
            err_lower = str(ex).lower()
            if "package_already_shipped" in err_lower or "already been shipped" in err_lower or "already shipped" in err_lower:
                self.record_ship_order_metric("skipped_already_shipped", order_sn=order_sn, detail=str(ex))
                raise ShopeeMartShipPrecheckError(
                    f"Đơn {order_sn} đã được giao/xác nhận vận chuyển trước đó (phát hiện từ get_shipping_parameter): {ex}",
                    reason_code="already_shipped",
                ) from ex
            if "not_ready_to_ship" in err_lower or "ship_order_not_ready" in err_lower:
                self.record_ship_order_metric("skipped_not_ready", order_sn=order_sn, detail=str(ex))
                raise ShopeeMartShipPrecheckError(
                    f"Đơn {order_sn} chưa sẵn sàng giao hàng (phát hiện từ get_shipping_parameter): {ex}",
                    reason_code="not_ready",
                ) from ex
            self.record_ship_order_metric("skipped_param_invalid", order_sn=order_sn, detail=str(ex))
            raise ShopeeMartShipPrecheckError(
                f"Không thể lấy get_shipping_parameter cho đơn {order_sn} — hủy gọi ship_order để tránh lỗi tham số: {ex}",
                reason_code="param_fetch_failed",
            ) from ex

        resp_data = (param_resp.get("response") if isinstance(param_resp, dict) else None) or (
            param_resp if isinstance(param_resp, dict) else {}
        )
        info_needed = resp_data.get("info_needed") or {}
        if not isinstance(info_needed, dict):
            info_needed = {}
        pickup_info = resp_data.get("pickup") if isinstance(resp_data.get("pickup"), dict) else {}
        dropoff_info = resp_data.get("dropoff") if isinstance(resp_data.get("dropoff"), dict) else {}
        address_list = pickup_info.get("address_list") or []

        has_pickup = info_needed.get("pickup") is not None
        has_dropoff = info_needed.get("dropoff") is not None
        has_ni = info_needed.get("non_integrated") is not None

        if has_pickup or (not info_needed and address_list):
            required_pickup = {str(f).strip() for f in (info_needed.get("pickup") or []) if f}
            pickup_payload, pickup_err = self._build_pickup_payload(order_sn, required_pickup, address_list)
            if pickup_payload is not None:
                ship_body["pickup"] = pickup_payload
            elif has_dropoff:
                # Dual pickup/dropoff carrier: pickup has no available slot/address -> safely try dropoff
                required_dropoff = {str(f).strip() for f in (info_needed.get("dropoff") or []) if f}
                dropoff_payload, dropoff_err = self._build_dropoff_payload(order_sn, required_dropoff, dropoff_info)
                if dropoff_payload is not None:
                    ship_body["dropoff"] = dropoff_payload
                else:
                    detail = f"{pickup_err} Fallback dropoff cũng không khả dụng: {dropoff_err}"
                    self.record_ship_order_metric("skipped_param_invalid", order_sn=order_sn, detail=detail)
                    raise ShopeeMartShipPrecheckError(detail, reason_code="invalid_param")
            else:
                self.record_ship_order_metric("skipped_param_invalid", order_sn=order_sn, detail=pickup_err or "")
                raise ShopeeMartShipPrecheckError(pickup_err or f"Tham số pickup không hợp lệ cho đơn {order_sn}.", reason_code="invalid_param")
        elif has_dropoff:
            required_dropoff = {str(f).strip() for f in (info_needed.get("dropoff") or []) if f}
            dropoff_payload, dropoff_err = self._build_dropoff_payload(order_sn, required_dropoff, dropoff_info)
            if dropoff_payload is None:
                self.record_ship_order_metric("skipped_param_invalid", order_sn=order_sn, detail=dropoff_err or "")
                raise ShopeeMartShipPrecheckError(dropoff_err or f"Tham số dropoff không hợp lệ cho đơn {order_sn}.", reason_code="invalid_param")
            ship_body["dropoff"] = dropoff_payload
        elif has_ni:
            required_ni = {str(f).strip() for f in (info_needed.get("non_integrated") or []) if f}
            if "tracking_no" in required_ni or "tracking_number" in required_ni:
                detail = f"Đơn {order_sn} yêu cầu non_integrated.tracking_number thủ công — bỏ qua gọi ship_order tự động."
                self.record_ship_order_metric("skipped_param_invalid", order_sn=order_sn, detail=detail)
                raise ShopeeMartShipPrecheckError(detail, reason_code="invalid_param")
            ship_body["non_integrated"] = {}
        else:
            is_sandbox_resp = isinstance(param_resp, dict) and param_resp.get("message") == "sandbox_mode_success"
            has_valid_shipping_obj = any(
                isinstance(resp_data.get(k), dict) for k in ("pickup", "dropoff", "non_integrated")
            )
            if self.is_configured and not is_sandbox_resp and not has_valid_shipping_obj:
                detail = f"Đơn {order_sn}: get_shipping_parameter không trả về info_needed/pickup/dropoff hợp lệ."
                self.record_ship_order_metric("skipped_param_invalid", order_sn=order_sn, detail=detail)
                raise ShopeeMartShipPrecheckError(detail, reason_code="invalid_param")
            if isinstance(resp_data.get("dropoff"), dict) or is_sandbox_resp or not self.is_configured:
                ship_body["dropoff"] = {}
            elif isinstance(resp_data.get("non_integrated"), dict):
                ship_body["non_integrated"] = {}
            else:
                detail = f"Đơn {order_sn}: get_shipping_parameter không có đối tượng dropoff/non_integrated hợp lệ."
                self.record_ship_order_metric("skipped_param_invalid", order_sn=order_sn, detail=detail)
                raise ShopeeMartShipPrecheckError(detail, reason_code="invalid_param")

        max_attempts = 3
        last_ship_ex: Optional[Exception] = None
        for attempt in range(max_attempts):
            if attempt > 0:
                # Back off with jitter FIRST before checking if the previous POST succeeded on Shopee
                await asyncio.sleep(0.8 * attempt + random.uniform(0.1, 0.35))
                det: Optional[Dict[str, Any]] = None
                det_err: Optional[Exception] = None
                for det_try in range(2):
                    try:
                        det = await self.get_order_detail(order_sn=order_sn, shop_id=shop_id)
                        det_err = None
                        break
                    except Exception as check_ex:
                        det_err = check_ex
                        if det_try == 0:
                            await asyncio.sleep(0.5)
                if det_err is not None:
                    # Do NOT fire a blind duplicate POST when order status cannot be verified on retry
                    logger.warning(
                        f"ShopeeMart ship_order retry aborted for {order_sn}: get_order_detail failed twice ({det_err})"
                    )
                    self.record_ship_order_metric(
                        "failed",
                        order_sn=order_sn,
                        detail=f"retry_verify_failed:{str(det_err)[:160]}",
                    )
                    if last_ship_ex is not None:
                        raise last_ship_ex from det_err
                    raise det_err
                olist = (det.get("response") or {}).get("order_list") or [] if isinstance(det, dict) else []
                live_ord = olist[0] if olist and isinstance(olist[0], dict) else {}
                live_st = str(live_ord.get("order_status") or "").strip().upper()
                if live_st in SHOPEE_ALREADY_SHIPPED_ORDER_STATUSES:
                    self.record_ship_order_metric(
                        "succeeded",
                        order_sn=order_sn,
                        detail=f"verified_after_transient_retry:{live_st}",
                    )
                    return {"error": "", "message": "verified_after_transient_retry", "response": {"order_status": live_st}}
                if live_st in SHOPEE_NON_SHIPPABLE_ORDER_STATUSES:
                    detail = f"Đơn {order_sn} đã chuyển sang trạng thái '{live_st}' trong lúc thử lại — dừng gọi ship_order."
                    self.record_ship_order_metric("skipped_not_ready", order_sn=order_sn, detail=detail)
                    raise ShopeeMartShipPrecheckError(detail, reason_code="not_ready")
                pkg_list = [p for p in (live_ord.get("package_list") or []) if isinstance(p, dict)]
                if clean_pkg_no:
                    for p in pkg_list:
                        if str(p.get("package_number") or "").strip() == clean_pkg_no:
                            pkg_st = str(p.get("logistics_status") or "").strip().upper()
                            if pkg_st in SHOPEE_ARRANGED_PACKAGE_LOGISTICS_STATUSES:
                                self.record_ship_order_metric(
                                    "succeeded",
                                    order_sn=order_sn,
                                    detail=f"verified_pkg_after_transient_retry:{clean_pkg_no}:{pkg_st}",
                                )
                                return {
                                    "error": "",
                                    "message": "verified_after_transient_retry",
                                    "response": {"order_status": live_st, "package_number": clean_pkg_no, "logistics_status": pkg_st},
                                }
                elif pkg_list:
                    # Single-package order: Shopee often keeps order_status=READY_TO_SHIP briefly
                    # while immediately setting package_list[0].logistics_status=LOGISTICS_REQUEST_CREATED.
                    pkg_statuses = [str(p.get("logistics_status") or "").strip().upper() for p in pkg_list]
                    if all(st in SHOPEE_ARRANGED_PACKAGE_LOGISTICS_STATUSES for st in pkg_statuses):
                        self.record_ship_order_metric(
                            "succeeded",
                            order_sn=order_sn,
                            detail=f"verified_pkg_after_transient_retry:single:{','.join(pkg_statuses)}",
                        )
                        return {
                            "error": "",
                            "message": "verified_after_transient_retry",
                            "response": {"order_status": live_st, "logistics_status": pkg_statuses[0]},
                        }

            try:
                res = await self.call_api(
                    method="POST",
                    path="/api/v2/logistics/ship_order",
                    shop_id=shop_id,
                    body=ship_body,
                )
                self.record_ship_order_metric("succeeded", order_sn=order_sn)
                return res
            except Exception as ship_ex:
                last_ship_ex = ship_ex
                ship_err_lower = str(ship_ex).lower()
                if attempt > 0 and (
                    "package_already_shipped" in ship_err_lower
                    or "already been shipped" in ship_err_lower
                ):
                    self.record_ship_order_metric(
                        "succeeded",
                        order_sn=order_sn,
                        detail="verified_already_shipped_on_retry",
                    )
                    return {
                        "error": "",
                        "message": "verified_already_shipped_on_retry",
                        "response": {"order_sn": order_sn},
                    }
                if attempt + 1 < max_attempts and self._is_transient_ship_error(ship_ex):
                    logger.warning(
                        f"ShopeeMart ship_order transient error for {order_sn} (attempt {attempt + 1}/{max_attempts}): {ship_ex}; retrying..."
                    )
                    continue
                self.record_ship_order_metric("failed", order_sn=order_sn, detail=str(ship_ex))
                raise

        raise RuntimeError(f"ShopeeMart ship_order failed after {max_attempts} attempts for {order_sn}")

    async def cancel_order(
        self,
        order_sn: str,
        shop_id: Optional[str] = None,
        cancel_reason: str = "OUT_OF_STOCK",
        item_list: Optional[List[Dict[str, Any]]] = None
    ) -> Dict[str, Any]:
        """
        Cancel order on Shopee due to stock shortage or store operational constraints.
        Endpoint: POST /api/v2/order/cancel_order
        """
        return await self.call_api(
            method="POST",
            path="/api/v2/order/cancel_order",
            shop_id=shop_id,
            body={
                "order_sn": order_sn,
                "cancel_reason": cancel_reason,
                "item_list": item_list or []
            }
        )

    async def get_item_base_info(
        self,
        item_id_list: List[int],
        shop_id: Optional[str] = None
    ) -> Dict[str, Any]:
        """
        Fetch base product details (including item_sku, item_name, price, stock) for up to 50 item_ids.
        Endpoint: GET /api/v2/product/get_item_base_info
        """
        joined_ids = ",".join(str(i) for i in item_id_list)
        return await self.call_api(
            method="GET",
            path="/api/v2/product/get_item_base_info",
            shop_id=shop_id,
            params={"item_id_list": joined_ids}
        )

    async def get_item_limit(
        self,
        shop_id: Optional[str] = None,
    ) -> Dict[str, Any]:
        """
        Fetch item listing limit quotas (`item_count_limit.max_limit`) for a Shopee shop.
        Endpoint: GET /api/v2/product/get_item_limit
        """
        return await self.call_api(
            method="GET",
            path="/api/v2/product/get_item_limit",
            shop_id=shop_id,
        )

    async def get_item_list(
        self,
        shop_id: Optional[str] = None,
        item_status: str = "NORMAL",
        offset: int = 0,
        page_size: int = 100,
    ) -> Dict[str, Any]:
        """
        Fetch paginated item IDs and summary statuses (`NORMAL`, `UNLIST`, `BANNED`).
        Endpoint: GET /api/v2/product/get_item_list
        """
        return await self.call_api(
            method="GET",
            path="/api/v2/product/get_item_list",
            shop_id=shop_id,
            params={
                "offset": int(offset),
                "page_size": max(1, min(100, int(page_size))),
                "item_status": str(item_status or "NORMAL"),
            },
        )

    async def get_shop_info(
        self,
        shop_id: Optional[str] = None,
    ) -> Dict[str, Any]:
        """
        Fetch Shopee shop profile including `is_mart_shop`.
        Endpoint: GET /api/v2/shop/get_shop_info
        """
        return await self.call_api(
            method="GET",
            path="/api/v2/shop/get_shop_info",
            shop_id=shop_id,
        )

    async def get_model_list(
        self,
        item_id: int,
        shop_id: Optional[str] = None,
    ) -> Dict[str, Any]:
        """
        Fetch variation/model list and per-model prices/SKUs for a Shopee item (`has_model=True`).
        Endpoint: GET /api/v2/product/get_model_list
        """
        return await self.call_api(
            method="GET",
            path="/api/v2/product/get_model_list",
            shop_id=shop_id,
            params={"item_id": int(item_id)},
        )

    async def update_stock(
        self,
        shop_id: str,
        stock_list: List[Dict[str, Any]],
        item_id: Optional[int] = None
    ) -> Dict[str, Any]:
        """
        Update item available stock on Shopee Open Platform v2.
        Supports both single-item Shopee v2 standard (item_id + stock_list with seller_stock)
        and batch stock_list payloads.
        Endpoint: POST /api/v2/product/update_stock
        """
        body: Dict[str, Any] = {"stock_list": stock_list}
        if item_id is not None:
            body["item_id"] = int(item_id)
        return await self.call_api(
            method="POST",
            path="/api/v2/product/update_stock",
            shop_id=shop_id,
            body=body
        )

    async def batch_update_outlet_price(
        self,
        shop_id: str,
        price_list: Optional[List[Dict[str, Any]]] = None,
        item_list: Optional[List[Dict[str, Any]]] = None,
    ) -> Dict[str, Any]:
        """
        Batch update retail outlet prices on Shopee Instant Mart.
        Endpoint: POST /api/v2/product/batch_update_outlet_price
        """
        entries = item_list if item_list is not None else (price_list or [])
        return await self.call_api(
            method="POST",
            path="/api/v2/product/batch_update_outlet_price",
            shop_id=shop_id,
            body={"item_list": entries},
        )

    # ==========================================================================
    # 5. Product Listing, Publishing & Mass Outlet Management
    # ==========================================================================

    _TRUSTED_HTTP_UPGRADE_HOSTS = frozenset({
        "product.hstatic.net",
        "file.hstatic.net",
        "theme.hstatic.net",
    })

    @staticmethod
    def _assert_global_ip(ip_str: str) -> None:
        """Ensure an IP address (and any IPv4-mapped IPv6 form) is globally routable."""
        clean_ip = str(ip_str).split("%", 1)[0].strip()
        ip_obj = ipaddress.ip_address(clean_ip)
        if not ip_obj.is_global:
            raise ValueError("Không được phép tải ảnh từ dải IP nội bộ/riêng tư.")
        mapped = getattr(ip_obj, "ipv4_mapped", None)
        if mapped is not None and not mapped.is_global:
            raise ValueError("Không được phép tải ảnh từ dải IP nội bộ/riêng tư.")

    @classmethod
    def _normalize_image_url(cls, image_url: str) -> str:
        """Upgrade plain http:// URLs on trusted Haravan CDN hosts to https:// without loosening SSRF checks."""
        cleaned = str(image_url or "").strip()
        parsed = urlparse(cleaned)
        host = (parsed.hostname or "").strip().lower()
        if (
            parsed.scheme.lower() == "http"
            and host in cls._TRUSTED_HTTP_UPGRADE_HOSTS
            and not parsed.username
            and not parsed.password
            and parsed.port in (None, 80)
        ):
            return urlunparse(parsed._replace(scheme="https", netloc=host))
        return cleaned

    @classmethod
    def _validate_image_url_parts(cls, image_url: str) -> str:
        """Validate HTTPS scheme, non-internal hostname, and return normalized hostname."""
        parsed = urlparse(image_url)
        if parsed.scheme.lower() != "https" or not parsed.hostname:
            raise ValueError("URL ảnh không hợp lệ (chỉ chấp nhận giao thức https://).")
        if parsed.username or parsed.password:
            raise ValueError("URL ảnh không được chứa thông tin xác thực.")

        hostname = parsed.hostname.strip().lower()
        if (
            hostname in ("localhost", "host.docker.internal")
            or hostname.endswith(".local")
            or hostname.endswith(".internal")
        ):
            raise ValueError("Không được phép tải ảnh từ địa chỉ mạng nội bộ.")

        try:
            ipaddress.ip_address(hostname)
        except ValueError:
            pass
        else:
            cls._assert_global_ip(hostname)

        return hostname

    @classmethod
    def _validate_external_image_url(cls, image_url: str) -> None:
        """Synchronous SSRF check for external image URLs (HTTPS only, globally routable IPs)."""
        hostname = cls._validate_image_url_parts(image_url)
        try:
            addr_infos = socket.getaddrinfo(hostname, None)
        except socket.gaierror as exc:
            raise ValueError(f"Không thể phân giải tên miền ảnh: {exc}") from exc

        for info in addr_infos:
            cls._assert_global_ip(info[4][0])

    @classmethod
    async def _validate_external_image_url_async(cls, image_url: str) -> None:
        """Async SSRF check resolving DNS on the event loop executor without blocking."""
        hostname = cls._validate_image_url_parts(image_url)
        try:
            addr_infos = await asyncio.get_running_loop().getaddrinfo(hostname, None)
        except OSError as exc:
            raise ValueError(f"Không thể phân giải tên miền ảnh: {exc}") from exc

        for info in addr_infos:
            cls._assert_global_ip(info[4][0])

    @staticmethod
    def _detect_image_magic(img_bytes: bytes) -> Tuple[str, str]:
        """Validate image magic bytes and return `(extension, mime_type)`."""
        if img_bytes.startswith(b"\xff\xd8\xff"):
            return "jpg", "image/jpeg"
        if img_bytes.startswith(b"\x89PNG"):
            return "png", "image/png"
        if len(img_bytes) >= 12 and img_bytes[:4] == b"RIFF" and img_bytes[8:12] == b"WEBP":
            return "webp", "image/webp"
        if img_bytes.startswith(b"GIF8"):
            return "gif", "image/gif"
        raise ValueError("Nội dung ảnh tải về không khớp định dạng hợp lệ (JPEG, PNG, WEBP, GIF).")

    async def upload_image_from_url(self, image_url: str) -> Optional[str]:
        """
        Download an image from Poppies/Haravan CDN and upload to Shopee Media Space
        to obtain a valid Shopee image_id required by v2.product.add_item.
        Endpoint: POST /api/v2/media_space/upload_image
        """
        if not image_url:
            return None
        normalized_url = self._normalize_image_url(image_url)
        await self._validate_external_image_url_async(normalized_url)
        if not self.is_configured:
            digest = hashlib.md5(normalized_url.encode("utf-8")).hexdigest()[:12]
            return f"vn-sandbox-img-{digest}"

        timestamp = int(time.time())
        path = "/api/v2/media_space/upload_image"
        sign = self.generate_public_sign(path, timestamp)
        query_params = {
            "partner_id": self.partner_id,
            "timestamp": timestamp,
            "sign": sign,
        }

        client = self._get_http_client()
        async with client.stream("GET", normalized_url, follow_redirects=False, timeout=25.0) as img_resp:
            img_resp.raise_for_status()
            content_length_hdr = img_resp.headers.get("content-length")
            if content_length_hdr is not None:
                try:
                    if int(content_length_hdr) > MAX_IMAGE_DOWNLOAD_BYTES:
                        raise ValueError("Image exceeds maximum allowed download size (15 MB).")
                except ValueError as exc:
                    if "exceeds maximum" in str(exc):
                        raise
            chunks: List[bytes] = []
            total_bytes = 0
            async for chunk in img_resp.aiter_bytes():
                total_bytes += len(chunk)
                if total_bytes > MAX_IMAGE_DOWNLOAD_BYTES:
                    raise ValueError("Image exceeds maximum allowed download size (15 MB).")
                chunks.append(chunk)
            img_bytes = b"".join(chunks)

        ext, verified_mime = self._detect_image_magic(img_bytes)
        files = {"image": (f"product.{ext}", img_bytes, verified_mime)}

        up_resp = await client.post(
            f"{self.base_url}{path}",
            params=query_params,
            files=files,
            timeout=25.0,
        )
        data = up_resp.json()
        if up_resp.status_code != 200 or data.get("error"):
            raise RuntimeError(
                f"Shopee upload_image error [{data.get('error')}]: {data.get('message')}"
            )
        image_info = (data.get("response") or {}).get("image_info") or {}
        return image_info.get("image_id")

    async def get_logistics_channel_list(self, shop_id: Optional[str] = None) -> List[Dict[str, Any]]:
        """
        Fetch enabled 3PL logistics channels configured on the Shopee shop.
        Endpoint: GET /api/v2/logistics/get_channel_list
        """
        if not self.is_configured:
            return [{"logistic_id": 5001, "enabled": True}]

        resp = await self.call_api(
            method="GET",
            path="/api/v2/logistics/get_channel_list",
            shop_id=shop_id,
        )
        channels = (resp.get("response") or {}).get("logistics_channel_list") or []
        enabled_list: List[Dict[str, Any]] = []
        for ch in channels:
            if ch.get("enabled") and not ch.get("mask_channel_id"):
                cid = ch.get("logistics_channel_id")
                if cid is not None:
                    enabled_list.append({"logistic_id": int(cid), "enabled": True})
        return enabled_list

    async def recommend_category(self, item_name: str, shop_id: Optional[str] = None) -> int:
        """
        Ask Shopee v2 to recommend ranked leaf category_ids for an item name.
        Endpoint: GET /api/v2/product/category_recommend
        Shopee returns ranked recommendations best-first, so cat_ids[0] is the top leaf match.
        """
        if not self.is_configured:
            return 100144

        try:
            resp = await self.call_api(
                method="GET",
                path="/api/v2/product/category_recommend",
                shop_id=shop_id,
                params={"item_name": item_name},
            )
            cat_ids = (resp.get("response") or {}).get("category_id") or []
            if isinstance(cat_ids, list) and cat_ids:
                # Shopee category_recommend returns ranked leaf categories best-first: [0]
                return int(cat_ids[0])
        except Exception as ex:
            logger.warning(f"Could not auto-recommend Shopee category for '{item_name}': {ex}")
        return 100144

    @staticmethod
    def _attr_value_labels(val: Dict[str, Any]) -> List[str]:
        """Extract lowercase display labels (base name + localized translations) for an attribute value."""
        labels: List[str] = []
        base_name = str(val.get("name") or "").strip().lower()
        if base_name:
            labels.append(base_name)
        for ml in val.get("multi_lang") or []:
            if isinstance(ml, dict):
                txt = str(ml.get("value") or "").strip().lower()
                if txt:
                    labels.append(txt)
        return labels

    @classmethod
    def _pick_origin_attr_value(
        cls, values: List[Dict[str, Any]], country_origin: Optional[str]
    ) -> Dict[str, Any]:
        """Select the best Region of Origin attribute value from Shopee's attribute tree."""
        generic_origins = {"nhập khẩu", "nhap khau", "imported", "khác", "others", "other"}
        origin_clean = str(country_origin or "").strip().lower()
        if origin_clean and origin_clean not in generic_origins:
            for v in values:
                if any(origin_clean == lbl for lbl in cls._attr_value_labels(v)):
                    return v
            for v in values:
                if any(origin_clean in lbl or lbl in origin_clean for lbl in cls._attr_value_labels(v)):
                    return v

        for target in (("others", "khác", "other"), ("vietnam", "việt nam")):
            for v in values:
                if any(lbl in target for lbl in cls._attr_value_labels(v)):
                    return v
        return values[0]

    @staticmethod
    def _pick_shelf_life_attr_value(
        values: List[Dict[str, Any]], shelf_life_days: Optional[int]
    ) -> Dict[str, Any]:
        """Select the Shelf Life attribute value matching or rounding up to `shelf_life_days`."""
        target_months = (
            max(1, round(float(shelf_life_days) / 30.0))
            if shelf_life_days is not None and float(shelf_life_days) > 0
            else 12
        )
        parsed: List[Tuple[int, Dict[str, Any]]] = []
        for v in values:
            raw_name = str(v.get("name") or "")
            m_month = re.search(r"(\d+)\s*(?:month|tháng)", raw_name, flags=re.IGNORECASE)
            if m_month:
                parsed.append((int(m_month.group(1)), v))
                continue
            m_year = re.search(r"(\d+)\s*(?:year|năm)", raw_name, flags=re.IGNORECASE)
            if m_year:
                parsed.append((int(m_year.group(1)) * 12, v))

        if not parsed:
            return values[-1]
        ge_options = [pair for pair in parsed if pair[0] >= target_months]
        if ge_options:
            return min(ge_options, key=lambda pair: pair[0])[1]
        return min(parsed, key=lambda pair: abs(pair[0] - target_months))[1]

    async def get_mandatory_attributes(
        self,
        category_id: int,
        shop_id: Optional[str] = None,
        country_origin: Optional[str] = None,
        shelf_life_days: Optional[int] = None,
    ) -> List[Dict[str, Any]]:
        """
        Fetch mandatory category attributes from `GET /api/v2/product/get_attribute_tree`
        and build a compliant `attribute_list` payload for `add_item`.
        """
        if not self.is_configured:
            return []

        try:
            resp = await self.call_api(
                method="GET",
                path="/api/v2/product/get_attribute_tree",
                shop_id=shop_id,
                params={"category_id_list": str(int(category_id)), "language": "vi"},
            )
            tree_entries = (resp.get("response") or {}).get("list") or []
            attrs = tree_entries[0].get("attribute_tree") or [] if tree_entries and isinstance(tree_entries[0], dict) else []
            out: List[Dict[str, Any]] = []
            for a in attrs:
                if not isinstance(a, dict) or not bool(a.get("mandatory") or a.get("is_mandatory")):
                    continue
                attr_id = a.get("attribute_id")
                if not attr_id:
                    continue
                attr_id_int = int(attr_id)
                attr_name = str(a.get("name") or "").strip().lower()
                values = [v for v in (a.get("attribute_value_list") or []) if isinstance(v, dict) and v.get("value_id") is not None]
                if values:
                    if attr_id_int == 100037 or "origin" in attr_name or "xuất xứ" in attr_name:
                        picked = self._pick_origin_attr_value(values, country_origin)
                    elif attr_id_int == 100010 or "shelf" in attr_name or "hạn sử dụng" in attr_name:
                        picked = self._pick_shelf_life_attr_value(values, shelf_life_days)
                    else:
                        picked = next(
                            (v for v in values if any(lbl in ("others", "khác", "updating") for lbl in self._attr_value_labels(v))),
                            values[0],
                        )
                    out.append({
                        "attribute_id": attr_id_int,
                        "attribute_value_list": [{"value_id": int(picked["value_id"])}],
                    })
                else:
                    attr_info = a.get("attribute_info") or {}
                    val_type = int(attr_info.get("input_validation_type") or 2)
                    orig_val = "1" if val_type in (1, 3) else "Updating"
                    out.append({
                        "attribute_id": attr_id_int,
                        "attribute_value_list": [{"value_id": 0, "original_value_name": orig_val}],
                    })
            return out
        except Exception as ex:
            logger.warning(f"Could not load mandatory attributes for Shopee category {category_id}: {ex}")
            return []

    @staticmethod
    def _estimate_weight_kg(
        item_name: str,
        net_weight_kg: Optional[float] = None,
        default_net_kg: float = 0.4
    ) -> float:
        """
        Tính trọng lượng đóng gói sản phẩm (package gross weight in kg):
        Quy tắc nghiệp vụ: Cứ +100 gram (0.1 kg) khối lượng bao bì / đóng gói
        so với khối lượng tịnh (net weight) của sản phẩm.
        """
        # 1. Nếu có khối lượng tịnh truyền vào trực tiếp
        if net_weight_kg is not None and net_weight_kg > 0:
            return max(0.1, round(float(net_weight_kg) + 0.1, 3))

        # 2. Bóc tách khối lượng tịnh từ tên sản phẩm tiếng Việt (ví dụ: '250G', '1.5kg', '500ml')
        m_kg = re.search(r"(\d+(?:[.,]\d+)?)\s*kg\b", item_name, flags=re.IGNORECASE)
        if m_kg:
            val = float(m_kg.group(1).replace(",", "."))
            return max(0.1, round(val + 0.1, 3))

        m_g = re.search(r"(\d+(?:[.,]\d+)?)\s*(?:g|gr|gram)\b", item_name, flags=re.IGNORECASE)
        if m_g:
            val = float(m_g.group(1).replace(",", ".")) / 1000.0
            return max(0.1, round(val + 0.1, 3))

        m_ml = re.search(r"(\d+(?:[.,]\d+)?)\s*ml\b", item_name, flags=re.IGNORECASE)
        if m_ml:
            val = float(m_ml.group(1).replace(",", ".")) / 1000.0
            return max(0.1, round(val + 0.1, 3))

        # 3. Mặc định: net weight 0.4 kg + 0.1 kg đóng gói = 0.5 kg
        return max(0.1, round(default_net_kg + 0.1, 3))

    async def push_erp_product_to_shopee(
        self,
        *,
        sku: str,
        name: str,
        price: float,
        stock: int,
        unit: Optional[str] = None,
        barcode: Optional[str] = None,
        description: Optional[str] = None,
        image_url: Optional[str] = None,
        shop_id: Optional[str] = None,
        category_id: Optional[int] = None,
        net_weight_kg: Optional[float] = None,
        country_origin: Optional[str] = None,
        shelf_life_days: Optional[int] = None,
        attribute_list: Optional[List[Dict[str, Any]]] = None,
    ) -> Dict[str, Any]:
        """
        End-to-end helper to push a Poppies ERP product to Shopee Open Platform v2:
        1. Uploads product image to Shopee Media Space (v2.media_space.upload_image)
        2. Resolves leaf category_id (v2.product.category_recommend)
        3. Resolves mandatory category attributes (v2.product.get_attribute_tree)
        4. Queries enabled 3PL channels (v2.logistics.get_channel_list)
        5. Calls v2.product.add_item with complete Shopee Live schema
        """
        target_shop = str(shop_id or self.mart_shop_id or self.default_shop_id or "")
        if not target_shop and self._token_cache:
            target_shop = next(iter(self._token_cache.keys()))

        # Ensure Shopee title length rules (10..120 chars)
        clean_name = (name or "").strip()
        if len(clean_name) < 10:
            clean_name = f"{clean_name} - Nam An Market"
        clean_name = clean_name[:120]

        # Ensure Shopee description length rules (100..3000 chars)
        clean_desc = (description or "").strip()
        if len(clean_desc) < 100:
            details = []
            if clean_desc:
                details.append(clean_desc)
            details.extend([
                f"{clean_name} — Phân phối chính hãng bởi hệ thống siêu thị thực phẩm Nam An Market.",
                f"- Mã sản phẩm (SKU): {sku}",
            ])
            if barcode and str(barcode).strip():
                details.append(f"- Mã vạch (Barcode): {str(barcode).strip()}")
            if unit and str(unit).strip():
                details.append(f"- Quy cách / Đơn vị tính: {str(unit).strip()}")
            details.append("- Cam kết chất lượng an toàn thực phẩm, nguồn gốc xuất xứ rõ ràng, bảo quản tiêu chuẩn tại chuỗi cửa hàng Nam An Market.")
            clean_desc = "\n".join(details)
        if len(clean_desc) > 3000:
            clean_desc = clean_desc[:3000]

        image_id = await self.upload_image_from_url(image_url) if image_url else None
        resolved_category_id = category_id or await self.recommend_category(clean_name, shop_id=target_shop)
        resolved_attrs = (
            attribute_list
            if attribute_list is not None
            else (
                await self.get_mandatory_attributes(
                    category_id=int(resolved_category_id),
                    shop_id=target_shop,
                    country_origin=country_origin,
                    shelf_life_days=shelf_life_days,
                )
                if self.is_configured
                else []
            )
        )
        logistic_info = await self.get_logistics_channel_list(shop_id=target_shop)
        weight_kg = self._estimate_weight_kg(clean_name, net_weight_kg=net_weight_kg)

        item_payload: Dict[str, Any] = {
            "original_price": float(round(price)),
            "description": clean_desc,
            "weight": weight_kg,
            "item_name": clean_name,
            "item_status": "NORMAL",
            "dimension": {
                "package_length": 20,
                "package_width": 15,
                "package_height": 8,
            },
            "category_id": int(resolved_category_id),
            "item_sku": str(sku),
            "brand": {
                "brand_id": 0,
                "original_brand_name": "NoBrand",
            },
            "seller_stock": [
                {"stock": max(0, int(stock))}
            ],
        }
        if image_id:
            item_payload["image"] = {"image_id_list": [image_id]}
        if logistic_info:
            item_payload["logistic_info"] = logistic_info
        if resolved_attrs:
            item_payload["attribute_list"] = resolved_attrs

        api_result = await self.add_item(shop_id=target_shop, item_data=item_payload)
        return {
            "mode": "LIVE" if self.is_configured else "SANDBOX_SIMULATION",
            "is_configured": self.is_configured,
            "shop_id": target_shop or None,
            "payload_sent": item_payload,
            "shopee_response": api_result,
        }

    async def add_item(self, shop_id: str, item_data: Dict[str, Any]) -> Dict[str, Any]:
        """
        Create a new Mart SKU on the primary Mart shop.
        Endpoint: POST /api/v2/product/add_item
        """
        return await self.call_api(
            method="POST",
            path="/api/v2/product/add_item",
            shop_id=shop_id,
            body=item_data
        )

    async def update_item(self, shop_id: str, item_id: int, update_data: Dict[str, Any]) -> Dict[str, Any]:
        """
        Update existing Mart item details.
        Endpoint: POST /api/v2/product/update_item
        """
        payload = {"item_id": item_id, **update_data}
        return await self.call_api(
            method="POST",
            path="/api/v2/product/update_item",
            shop_id=shop_id,
            body=payload
        )

    async def publish_item_to_outlet_shop(
        self,
        shop_id: str,
        item_id: int,
        outlet_shop_id_list: List[int],
        price_list: Optional[List[Dict[str, Any]]] = None,
        stock_list: Optional[List[Dict[str, Any]]] = None,
        original_price: Optional[float] = None,
        outlet_stock_map: Optional[Dict[int, int]] = None,
        item_status: str = "NORMAL",
        mart_model_ids: Optional[List[int]] = None,
        respect_limit_cooldown: bool = True,
    ) -> Dict[str, Any]:
        """
        Publish created Mart item to one or more Outlet Shops.
        Endpoint: POST /api/v2/product/publish_item_to_outlet_shop
        """
        if not self.is_configured:
            payload: Dict[str, Any] = {
                "mart_item_id": int(item_id),
                "outlet_shop_id_list": outlet_shop_id_list,
            }
            if price_list:
                payload["price_list"] = price_list
            if stock_list:
                payload["stock_list"] = stock_list
            return await self.call_api(
                method="POST",
                path="/api/v2/product/publish_item_to_outlet_shop",
                shop_id=shop_id,
                body=payload,
            )

        target_mids = [int(m) for m in mart_model_ids if int(m) >= 0] if mart_model_ids else [0]
        discovered_mid: Optional[int] = None

        def _build_publish_body(outlet_sid: int, mids: List[int]) -> Dict[str, Any]:
            models_payload: List[Dict[str, Any]] = []
            for mid in mids:
                m_entry: Dict[str, Any] = {"relate_mart_model_id": int(mid)}
                if original_price is not None and float(original_price) >= 1000:
                    m_entry["original_price"] = float(round(float(original_price)))
                if outlet_stock_map and outlet_sid in outlet_stock_map:
                    m_entry["seller_stock"] = [{"stock": max(0, int(outlet_stock_map[outlet_sid]))}]
                models_payload.append(m_entry)
            pub_item: Dict[str, Any] = {"model": models_payload}
            if item_status:
                pub_item["item_status"] = item_status
            return {
                "mart_item_id": int(item_id),
                "outlet_shop_id": outlet_sid,
                "publish_item": pub_item,
            }

        published_outlets: Dict[str, Dict[str, Any]] = {}
        failed_outlets: List[Dict[str, Any]] = []
        for raw_outlet_sid in outlet_shop_id_list:
            outlet_sid = int(raw_outlet_sid)
            if respect_limit_cooldown and self.is_outlet_listing_limit_active(outlet_sid):
                failed_outlets.append(
                    {
                        "outlet_shop_id": outlet_sid,
                        "error": "outlet_listing_limit_cooldown",
                        "skipped": True,
                    }
                )
                continue
            attempt_mids = [discovered_mid] if (discovered_mid and target_mids == [0]) else target_mids
            try:
                try:
                    resp = await self.call_api(
                        method="POST",
                        path="/api/v2/product/publish_item_to_outlet_shop",
                        shop_id=str(shop_id),
                        body=_build_publish_body(outlet_sid, attempt_mids),
                    )
                except Exception as first_ex:
                    m_rel = re.search(r"relate_model_id\s*:\s*(\d+)", str(first_ex)) if attempt_mids == [0] else None
                    if not m_rel or int(m_rel.group(1)) <= 0:
                        raise
                    discovered_mid = int(m_rel.group(1))
                    resp = await self.call_api(
                        method="POST",
                        path="/api/v2/product/publish_item_to_outlet_shop",
                        shop_id=str(shop_id),
                        body=_build_publish_body(outlet_sid, [discovered_mid]),
                    )

                resp_body = resp.get("response") or {}
                outlet_item_id = (
                    resp_body.get("item_id")
                    or resp_body.get("outlet_item_id")
                    or resp_body.get("publish_item_id")
                )
                published_outlets[str(outlet_sid)] = {
                    "item_id": int(outlet_item_id) if outlet_item_id else None,
                    "response": resp,
                }
            except Exception as ex:
                err_low = str(ex).lower()
                if "exceeds listing limit" in err_low or "lockid: 4" in err_low:
                    self._outlet_listing_limit_until[outlet_sid] = (
                        time.time() + OUTLET_LISTING_LIMIT_COOLDOWN_SECONDS
                    )
                    logger.warning(
                        f"Outlet shop {outlet_sid} reached ShopeeMart MPSKU listing limit; "
                        f"pausing auto-publish for {OUTLET_LISTING_LIMIT_COOLDOWN_SECONDS // 3600}h "
                        f"(item {item_id}): {ex}"
                    )
                else:
                    logger.warning(
                        f"Could not publish Mart item {item_id} to outlet shop {outlet_sid}: {ex}"
                    )
                failed_outlets.append({"outlet_shop_id": outlet_sid, "error": str(ex)})

        return {
            "mart_item_id": int(item_id),
            "mart_shop_id": str(shop_id),
            "published_outlets": published_outlets,
            "failed_outlets": failed_outlets,
            "success_count": len(published_outlets),
            "error_count": len(failed_outlets),
        }

    async def batch_update_outlet_stock(
        self,
        shop_id: str,
        outlet_stock_list: List[Dict[str, Any]]
    ) -> Dict[str, Any]:
        """
        Batch update stock across multiple Outlet shops.
        Endpoint: POST /api/v2/product/batch_update_outlet_stock
        """
        return await self.call_api(
            method="POST",
            path="/api/v2/product/batch_update_outlet_stock",
            shop_id=shop_id,
            body={"outlet_stock_list": outlet_stock_list}
        )

    # ==========================================================================
    # 6. Logistics, Tracking & Airway Bill (AWB) Management
    # ==========================================================================

    async def get_tracking_number(self, order_sn: str, shop_id: Optional[str] = None) -> Dict[str, Any]:
        """
        Retrieve carrier tracking number for the order.
        Endpoint: GET /api/v2/logistics/get_tracking_number
        """
        return await self.call_api(
            method="GET",
            path="/api/v2/logistics/get_tracking_number",
            shop_id=shop_id,
            params={"order_sn": order_sn}
        )

    async def create_shipping_document(
        self,
        order_sn: str,
        document_type: str = "THERMAL_AIR_WAYBILL",
        shop_id: Optional[str] = None,
        package_number: Optional[str] = None,
        tracking_number: Optional[str] = None,
    ) -> Dict[str, Any]:
        """
        Generate printable shipping document / AWB label.
        Endpoint: POST /api/v2/logistics/create_shipping_document
        """
        entry: Dict[str, Any] = {
            "order_sn": order_sn,
            "shipping_document_type": document_type,
        }
        if package_number:
            entry["package_number"] = package_number
        if tracking_number:
            entry["tracking_number"] = tracking_number

        return await self.call_api(
            method="POST",
            path="/api/v2/logistics/create_shipping_document",
            shop_id=shop_id,
            body={"order_list": [entry]},
        )

    async def update_price(
        self,
        shop_id: str,
        item_id: int,
        original_price: Optional[float] = None,
        model_id: Optional[int] = None,
        price_list: Optional[List[Dict[str, Any]]] = None,
    ) -> Dict[str, Any]:
        """
        Update item (and optional model/variation) original retail price on Shopee Open Platform v2.
        Endpoint: POST /api/v2/product/update_price
        """
        if price_list:
            normalized_prices: List[Dict[str, Any]] = []
            for p_entry in price_list:
                if not isinstance(p_entry, dict) or p_entry.get("original_price") is None:
                    continue
                item_price: Dict[str, Any] = {
                    "original_price": float(round(float(p_entry["original_price"]), 2))
                }
                if p_entry.get("model_id") is not None and int(p_entry["model_id"]) > 0:
                    item_price["model_id"] = int(p_entry["model_id"])
                normalized_prices.append(item_price)
            if not normalized_prices:
                raise ValueError("price_list must contain at least one entry with original_price")
        else:
            if original_price is None:
                raise ValueError("original_price or price_list is required")
            single_entry: Dict[str, Any] = {
                "original_price": float(round(float(original_price), 2))
            }
            if model_id is not None and int(model_id) > 0:
                single_entry["model_id"] = int(model_id)
            normalized_prices = [single_entry]

        payload = {
            "item_id": int(item_id),
            "price_list": normalized_prices,
        }
        return await self.call_api(
            method="POST",
            path="/api/v2/product/update_price",
            shop_id=shop_id,
            body=payload,
        )

    async def batch_publish_item_to_outlet_shop(
        self,
        shop_id: str,
        publish_list: List[Dict[str, Any]],
    ) -> Dict[str, Any]:
        """
        Batch publish multiple Mart items to Outlet shops.
        Endpoint: POST /api/v2/product/batch_publish_item_to_outlet_shop
        """
        return await self.call_api(
            method="POST",
            path="/api/v2/product/batch_publish_item_to_outlet_shop",
            shop_id=shop_id,
            body={"publish_list": publish_list},
        )

    async def get_return_dispute_reason(
        self,
        return_sn: str,
        shop_id: Optional[str] = None,
    ) -> Dict[str, Any]:
        """
        Query available dispute reasons for a return request.
        Endpoint: GET /api/v2/returns/get_return_dispute_reason
        """
        return await self.call_api(
            method="GET",
            path="/api/v2/returns/get_return_dispute_reason",
            shop_id=shop_id,
            params={"return_sn": return_sn},
        )

    async def get_shipping_document_parameter(
        self,
        order_sn: str,
        shop_id: Optional[str] = None,
        package_number: Optional[str] = None,
    ) -> Dict[str, Any]:
        """
        Query available shipping document type and parameters for an order.
        Endpoint: POST /api/v2/logistics/get_shipping_document_parameter
        """
        entry: Dict[str, Any] = {"order_sn": order_sn}
        if package_number:
            entry["package_number"] = package_number
        return await self.call_api(
            method="POST",
            path="/api/v2/logistics/get_shipping_document_parameter",
            shop_id=shop_id,
            body={"order_list": [entry]},
        )

    async def get_shipping_document_result(
        self,
        order_sn: str,
        document_type: str = "THERMAL_AIR_WAYBILL",
        shop_id: Optional[str] = None,
        package_number: Optional[str] = None,
    ) -> Dict[str, Any]:
        """
        Check the generation status of the shipping document (AWB).
        Endpoint: POST /api/v2/logistics/get_shipping_document_result
        """
        entry: Dict[str, Any] = {
            "order_sn": order_sn,
            "shipping_document_type": document_type,
        }
        if package_number:
            entry["package_number"] = package_number
        return await self.call_api(
            method="POST",
            path="/api/v2/logistics/get_shipping_document_result",
            shop_id=shop_id,
            body={"order_list": [entry]},
        )

    async def download_shipping_document_bytes(
        self,
        order_sn: str,
        document_type: str = "THERMAL_AIR_WAYBILL",
        shop_id: Optional[str] = None,
        package_number: Optional[str] = None,
    ) -> bytes:
        """
        Download real printable Airway Bill PDF bytes directly from Shopee.
        Endpoint: POST /api/v2/logistics/download_shipping_document
        """
        if not self.is_configured:
            # Fallback mock minimal PDF byte array for sandbox testing
            return b"%PDF-1.4\n1 0 obj<</Type/Catalog/Pages 2 0 R>>endobj\n2 0 obj<</Type/Pages/Kids[3 0 R]/Count 1>>endobj\n3 0 obj<</Type/Page/MediaBox[0 0 300 144]/Parent 2 0 R/Resources<<>>>>endobj\nxref\n0 4\n0000000000 65535 f\n0000000010 00000 n\n0000000053 00000 n\n0000000102 00000 n\ntrailer<</Size 4/Root 1 0 R>>\nstartxref\n185\n%%EOF"

        target_shop, access_token = await self.resolve_shop_and_token(shop_id)
        path = "/api/v2/logistics/download_shipping_document"
        entry: Dict[str, Any] = {
            "order_sn": order_sn,
            "shipping_document_type": document_type,
        }
        if package_number:
            entry["package_number"] = package_number

        full_url = f"{self.base_url}{path}"
        client = self._get_http_client()
        for attempt in range(2):
            timestamp = int(time.time())
            sign = self.generate_shop_sign(path, timestamp, access_token, target_shop)
            query_params = {
                "partner_id": self.partner_id or "SANDBOX",
                "timestamp": timestamp,
                "sign": sign,
                "access_token": access_token,
            }
            if target_shop:
                query_params["shop_id"] = target_shop

            try:
                resp = await client.post(
                    full_url,
                    params=query_params,
                    json={"shipping_document_type": document_type, "order_list": [entry]},
                    timeout=30.0,
                )
                if resp.content.startswith(b"%PDF") and resp.status_code < 400:
                    return resp.content

                err_code = "non_pdf_response"
                err_msg = f"HTTP {resp.status_code}" if resp.status_code >= 400 else "Shopee không trả về dữ liệu PDF vận đơn."
                try:
                    err_json = resp.json()
                    if isinstance(err_json, dict):
                        err_code = str(err_json.get("error") or err_code)
                        err_msg = str(err_json.get("message") or err_msg)
                except Exception:
                    pass

                if (
                    attempt == 0
                    and target_shop
                    and self._is_auth_token_error(resp.status_code, err_code, err_msg)
                ):
                    logger.warning(
                        f"ShopeeMart token rejected at {path} (shop={target_shop}); refreshing token and retrying once..."
                    )
                    await self.hydrate_from_db()
                    latest_cached = self._token_cache.get(target_shop) or {}
                    if latest_cached.get("access_token") and latest_cached.get("access_token") != access_token:
                        access_token = str(latest_cached["access_token"])
                    else:
                        refreshed = await self.refresh_access_token(target_shop)
                        access_token = refreshed.access_token
                    continue

                if resp.status_code >= 400 and err_code == "non_pdf_response":
                    resp.raise_for_status()
                raise ValueError(f"Shopee AWB chưa sẵn sàng ({err_code}): {err_msg}")
            except ValueError:
                raise
            except httpx.HTTPError as ex:
                safe_ex = _redact_url_secrets(str(ex))
                logger.error(f"ShopeeMart download_shipping_document_bytes HTTP error: {safe_ex}")
                raise RuntimeError(f"ShopeeMart AWB download error: {safe_ex}") from None

        raise RuntimeError("ShopeeMart AWB download failed after token retry")

    async def download_shipping_document(
        self,
        order_sn: str,
        document_type: str = "THERMAL_AIR_WAYBILL",
        shop_id: Optional[str] = None,
    ) -> Dict[str, Any]:
        """Wrapper returning shipping document result dict."""
        bytes_data = await self.download_shipping_document_bytes(order_sn, document_type, shop_id)
        return {
            "order_sn": order_sn,
            "document_type": document_type,
            "bytes_length": len(bytes_data) if bytes_data else 0,
            "message": "sandbox_mode_success" if not self.is_configured else "download_success",
        }

    async def fetch_or_create_shipping_document_pdf(
        self,
        order_sn: str,
        document_type: str = "THERMAL_AIR_WAYBILL",
        shop_id: Optional[str] = None,
    ) -> Tuple[bytes, str]:
        """
        Fetch printable Shopee AWB PDF bytes, automatically calling create_shipping_document
        + polling get_shipping_document_result if Shopee requires creating/printing first.
        Returns: (pdf_bytes, effective_document_type).
        """
        if not self.is_configured:
            pdf = await self.download_shipping_document_bytes(order_sn, document_type, shop_id)
            return pdf, document_type

        package_number: Optional[str] = None
        tracking_number: Optional[str] = None
        selected_doc_type = document_type or "THERMAL_AIR_WAYBILL"

        try:
            od = await self.get_order_detail(order_sn=order_sn, shop_id=shop_id)
            olist = (od.get("response") or {}).get("order_list") or []
            if olist and isinstance(olist[0], dict):
                pkgs = olist[0].get("package_list") or []
                if pkgs and isinstance(pkgs[0], dict):
                    package_number = str(pkgs[0].get("package_number") or "").strip() or None
        except Exception:
            package_number = None

        try:
            tr = await self.get_tracking_number(order_sn=order_sn, shop_id=shop_id)
            tracking_number = str(((tr.get("response") or {}).get("tracking_number")) or "").strip() or None
        except Exception:
            tracking_number = None

        try:
            param_res = await self.get_shipping_document_parameter(
                order_sn=order_sn,
                shop_id=shop_id,
                package_number=package_number,
            )
            rlist = (param_res.get("response") or {}).get("result_list") or []
            if rlist and isinstance(rlist[0], dict):
                selectable = [str(x) for x in (rlist[0].get("selectable_shipping_document_type") or []) if x]
                suggested = str(rlist[0].get("suggest_shipping_document_type") or "").strip()
                if selectable and selected_doc_type not in selectable:
                    if "THERMAL_AIR_WAYBILL" in selectable:
                        selected_doc_type = "THERMAL_AIR_WAYBILL"
                    elif "NORMAL_AIR_WAYBILL" in selectable:
                        selected_doc_type = "NORMAL_AIR_WAYBILL"
                    elif suggested and suggested in selectable:
                        selected_doc_type = suggested
                    else:
                        selected_doc_type = selectable[0]
        except Exception:
            pass

        # Step 1: Try downloading directly in case AWB was already created on Seller Centre
        try:
            pdf_bytes = await self.download_shipping_document_bytes(
                order_sn=order_sn,
                document_type=selected_doc_type,
                shop_id=shop_id,
                package_number=package_number,
            )
            return pdf_bytes, selected_doc_type
        except Exception:
            pass

        # Step 2: Create AWB print task on Shopee and poll until READY
        try:
            create_res = await self.create_shipping_document(
                order_sn=order_sn,
                document_type=selected_doc_type,
                shop_id=shop_id,
                package_number=package_number,
                tracking_number=tracking_number,
            )
        except ShopeeMartAPIError as api_ex:
            raise ValueError(
                _format_awb_failure_reason(
                    api_ex.fail_error or api_ex.error_code,
                    api_ex.fail_message or api_ex.api_message,
                    fallback=str(api_ex),
                )
            ) from None
        except RuntimeError as rt_ex:
            raise ValueError(
                _format_awb_failure_reason(None, None, fallback=str(rt_ex))
            ) from None

        fail_err, fail_msg = _extract_batch_fail_detail(create_res)
        if fail_err or fail_msg:
            raise ValueError(
                _format_awb_failure_reason(
                    fail_err or str(create_res.get("error") or ""),
                    fail_msg or str(create_res.get("message") or ""),
                )
            )
        if create_res.get("error"):
            raise ValueError(
                _format_awb_failure_reason(
                    str(create_res.get("error") or ""),
                    str(create_res.get("message") or ""),
                )
            )

        for _ in range(5):
            await asyncio.sleep(0.7)
            try:
                res_check = await self.get_shipping_document_result(
                    order_sn=order_sn,
                    document_type=selected_doc_type,
                    shop_id=shop_id,
                    package_number=package_number,
                )
                chk_list = (res_check.get("response") or {}).get("result_list") or []
                if chk_list and isinstance(chk_list[0], dict):
                    st = str(chk_list[0].get("status") or "").upper()
                    if st == "FAILED":
                        raise ValueError(
                            _format_awb_failure_reason(
                                chk_list[0].get("fail_error"),
                                chk_list[0].get("fail_message") or "FAILED",
                            )
                        )
                    if st == "READY":
                        break
            except ValueError:
                raise
            except Exception:
                continue

        pdf_bytes = await self.download_shipping_document_bytes(
            order_sn=order_sn,
            document_type=selected_doc_type,
            shop_id=shop_id,
            package_number=package_number,
        )
        return pdf_bytes, selected_doc_type

    # ==========================================================================
    # 7. Order Enhancements & Buyer Cancellation Handling
    # ==========================================================================

    async def get_order_list(
        self,
        time_from: int,
        time_to: int,
        order_status: Optional[str] = None,
        page_size: int = 50,
        shop_id: Optional[str] = None,
        time_range_field: str = "create_time",
        cursor: Optional[str] = None,
        response_optional_fields: Optional[str] = "order_status",
    ) -> Dict[str, Any]:
        """
        Query order list by time range and status for reconciliation.
        Endpoint: GET /api/v2/order/get_order_list
        """
        params: Dict[str, Any] = {
            "time_range_field": time_range_field or "create_time",
            "time_from": time_from,
            "time_to": time_to,
            "page_size": page_size,
        }
        if order_status:
            params["order_status"] = order_status
        if cursor:
            params["cursor"] = str(cursor)
        if response_optional_fields:
            params["response_optional_fields"] = response_optional_fields

        return await self.call_api(
            method="GET",
            path="/api/v2/order/get_order_list",
            shop_id=shop_id,
            params=params,
        )

    async def handle_buyer_cancellation(
        self,
        order_sn: str,
        operation: str = "ACCEPT",
        shop_id: Optional[str] = None
    ) -> Dict[str, Any]:
        """
        Accept or reject buyer's cancellation request.
        Endpoint: POST /api/v2/order/handle_buyer_cancellation
        """
        return await self.call_api(
            method="POST",
            path="/api/v2/order/handle_buyer_cancellation",
            shop_id=shop_id,
            body={
                "order_sn": order_sn,
                "operation": operation
            }
        )

    # ==========================================================================
    # 8. Return & Refund (RR) Management
    # ==========================================================================

    async def get_return_list(
        self,
        page_no: int = 0,
        page_size: int = 20,
        shop_id: Optional[str] = None
    ) -> Dict[str, Any]:
        """
        Retrieve list of return and refund applications.
        Endpoint: GET /api/v2/returns/get_return_list
        """
        return await self.call_api(
            method="GET",
            path="/api/v2/returns/get_return_list",
            shop_id=shop_id,
            params={"page_no": page_no, "page_size": page_size}
        )

    async def get_return_detail(self, return_sn: str, shop_id: Optional[str] = None) -> Dict[str, Any]:
        """
        Retrieve details of a specific return request.
        Endpoint: GET /api/v2/returns/get_return_detail
        """
        return await self.call_api(
            method="GET",
            path="/api/v2/returns/get_return_detail",
            shop_id=shop_id,
            params={"return_sn": return_sn}
        )

    async def confirm_return(self, return_sn: str, shop_id: Optional[str] = None) -> Dict[str, Any]:
        """
        Accept buyer's return / full refund application.
        Endpoint: POST /api/v2/returns/confirm
        """
        return await self.call_api(
            method="POST",
            path="/api/v2/returns/confirm",
            shop_id=shop_id,
            body={"return_sn": return_sn}
        )

    async def dispute_return(
        self,
        return_sn: str,
        dispute_reason: str,
        dispute_text_reason: str = "",
        email: str = "",
        shop_id: Optional[str] = None
    ) -> Dict[str, Any]:
        """
        Escalate return dispute to Shopee dispute mediation center.
        Endpoint: POST /api/v2/returns/dispute
        """
        return await self.call_api(
            method="POST",
            path="/api/v2/returns/dispute",
            shop_id=shop_id,
            body={
                "return_sn": return_sn,
                "dispute_reason": dispute_reason,
                "dispute_text_reason": dispute_text_reason,
                "email": email or ""
            }
        )

    # ==========================================================================
    # 9. Financials & Escrow Settlement (Optional)
    # ==========================================================================

    async def get_escrow_detail(self, order_sn: str, shop_id: Optional[str] = None) -> Dict[str, Any]:
        """
        Retrieve order escrow settlement statement.
        Endpoint: GET /api/v2/payment/get_escrow_detail
        """
        return await self.call_api(
            method="GET",
            path="/api/v2/payment/get_escrow_detail",
            shop_id=shop_id,
            params={"order_sn": order_sn}
        )

    async def get_wallet_transaction_list(
        self,
        page_no: int = 1,
        page_size: int = 20,
        shop_id: Optional[str] = None
    ) -> Dict[str, Any]:
        """
        Get wallet transaction history.
        Endpoint: GET /api/v2/payment/get_wallet_transaction_list
        """
        return await self.call_api(
            method="GET",
            path="/api/v2/payment/get_wallet_transaction_list",
            shop_id=shop_id,
            params={"page_no": page_no, "page_size": page_size}
        )

    # ==========================================================================
    # 8. Customer Reviews & Ratings Management (v2.product.get_comment)
    # ==========================================================================

    async def get_comments(
        self,
        shop_id: Optional[str] = None,
        item_id: Optional[int] = None,
        comment_id: Optional[int] = None,
        cursor: str = "",
        page_size: int = 20,
    ) -> Dict[str, Any]:
        """
        Query customer reviews, ratings and comments from Shopee Open Platform v2.
        Endpoint: GET /api/v2/product/get_comment
        """
        params: Dict[str, Any] = {
            "page_size": max(1, min(100, page_size)),
            "cursor": cursor or "",
        }
        if item_id is not None:
            params["item_id"] = int(item_id)
        if comment_id is not None:
            params["comment_id"] = int(comment_id)

        return await self.call_api(
            method="GET",
            path="/api/v2/product/get_comment",
            shop_id=shop_id,
            params=params,
        )

    async def reply_comment(
        self,
        comment_id: int,
        comment: str,
        shop_id: Optional[str] = None,
    ) -> Dict[str, Any]:
        """
        Send seller reply to a buyer's review / comment.
        Endpoint: POST /api/v2/product/reply_comment
        """
        payload = {
            "comment_id": int(comment_id),
            "comment": comment.strip(),
        }
        return await self.call_api(
            method="POST",
            path="/api/v2/product/reply_comment",
            shop_id=shop_id,
            body=payload,
        )

    def get_connection_status(self, shop_id: Optional[str] = None) -> ShopeeMartConnectionStatus:
        """Inspect and report the health of credentials and active access tokens."""
        self._load_credentials()
        self._load_token_cache()
        target_shop = self._pick_best_shop_id(shop_id)
        cached = self._token_cache.get(target_shop) if target_shop else None

        has_valid_token = False
        expires_at_iso = None

        if not self.is_configured:
            has_valid_token = True
            expires_at_iso = (datetime.now(timezone.utc) + timedelta(hours=4)).isoformat()
        elif cached and not cached.get("unlinked"):
            now = time.time()
            if float(cached.get("expires_at") or 0) > now or cached.get("refresh_token"):
                has_valid_token = True
                expires_at_iso = cached.get("expires_at_iso")

        return ShopeeMartConnectionStatus(
            is_configured=self.is_configured,
            has_valid_token=has_valid_token,
            token_expires_at=expires_at_iso,
            is_sandbox_mode=not self.is_configured,
            partner_id=self.partner_id if self.is_configured else None,
            shop_id=target_shop or None
        )

    async def get_shops_by_partner(
        self,
        page_no: int = 1,
        page_size: int = 100,
    ) -> Dict[str, Any]:
        """
        Query all Shopee shops currently authorized for this Partner App.
        Endpoint: GET /api/v2/public/get_shops_by_partner
        """
        self._load_credentials()
        if not self.is_configured:
            return {
                "authed_shop_list": [
                    {"shop_id": int(sid) if str(sid).isdigit() else sid, "simulated": True}
                    for sid in self._token_cache.keys()
                ],
                "more": False,
            }

        timestamp = int(time.time())
        path = "/api/v2/public/get_shops_by_partner"
        sign = self.generate_public_sign(path, timestamp)
        params = {
            "partner_id": self.partner_id,
            "timestamp": timestamp,
            "sign": sign,
            "page_no": max(1, int(page_no)),
            "page_size": max(1, min(100, int(page_size))),
        }
        client = self._get_http_client()
        resp = await client.get(f"{self.base_url}{path}", params=params, timeout=15.0)
        data = resp.json()
        if resp.status_code != 200 or data.get("error"):
            err_code = str(data.get("error") or "")
            err_msg = _redact_url_secrets(str(data.get("message") or "Failed to fetch authorized partner shops"))
            logger.warning(f"Shopee get_shops_by_partner error={err_code}, message={err_msg}")
            raise RuntimeError(f"ShopeeMart Partner Shops Error [{err_code}]: {err_msg}")
        return {
            "authed_shop_list": data.get("authed_shop_list") or [],
            "more": bool(data.get("more", False)),
        }

    # ==========================================================================
    # 9. Shop Discount / Promotion APIs (v2.discount.*)
    # ==========================================================================

    async def get_discount_list(
        self,
        shop_id: str,
        discount_status: str = "all",
        page_no: int = 1,
        page_size: int = 50,
    ) -> Dict[str, Any]:
        """
        Retrieve discounts configured on a ShopeeMart outlet/shop.
        Endpoint: GET /api/v2/discount/get_discount_list
        """
        res = await self.call_api(
            method="GET",
            path="/api/v2/discount/get_discount_list",
            shop_id=str(shop_id),
            params={
                "discount_status": str(discount_status or "all"),
                "page_no": max(1, int(page_no)),
                "page_size": max(1, min(100, int(page_size))),
            },
        )
        if res.get("response", {}).get("simulated"):
            res.setdefault("response", {})["discount_list"] = []
            res["response"]["more"] = False
        return res

    async def get_discount(
        self,
        shop_id: str,
        discount_id: int,
        page_no: int = 1,
        page_size: int = 50,
    ) -> Dict[str, Any]:
        """
        Retrieve items and promotion prices inside a Shopee discount campaign.
        Endpoint: GET /api/v2/discount/get_discount
        """
        res = await self.call_api(
            method="GET",
            path="/api/v2/discount/get_discount",
            shop_id=str(shop_id),
            params={
                "discount_id": int(discount_id),
                "page_no": max(1, int(page_no)),
                "page_size": max(1, min(100, int(page_size))),
            },
        )
        if res.get("response", {}).get("simulated"):
            res.setdefault("response", {})["item_list"] = []
            res["response"]["more"] = False
        return res

    async def add_discount(
        self,
        shop_id: str,
        discount_name: str,
        start_time: int,
        end_time: int,
    ) -> Dict[str, Any]:
        """
        Create a new Shopee shop discount activity (requires start_time > now + 1h, duration < 180d).
        Endpoint: POST /api/v2/discount/add_discount
        """
        res = await self.call_api(
            method="POST",
            path="/api/v2/discount/add_discount",
            shop_id=str(shop_id),
            body={
                "discount_name": str(discount_name).strip()[:100],
                "start_time": int(start_time),
                "end_time": int(end_time),
            },
        )
        resp_obj = res.get("response")
        if isinstance(resp_obj, dict) and resp_obj.get("simulated") and not resp_obj.get("discount_id"):
            resp_obj["discount_id"] = int(time.time() * 1000) % 10**12
        return res

    async def add_discount_item(
        self,
        shop_id: str,
        discount_id: int,
        item_list: List[Dict[str, Any]],
    ) -> Dict[str, Any]:
        """
        Add items (or model variations) with promotion prices to an existing Shopee discount.
        Endpoint: POST /api/v2/discount/add_discount_item
        """
        return await self.call_api(
            method="POST",
            path="/api/v2/discount/add_discount_item",
            shop_id=str(shop_id),
            body={
                "discount_id": int(discount_id),
                "item_list": item_list,
            },
        )

    async def update_discount_item(
        self,
        shop_id: str,
        discount_id: int,
        item_list: List[Dict[str, Any]],
    ) -> Dict[str, Any]:
        """
        Update promotion prices for items inside an existing Shopee discount.
        Endpoint: POST /api/v2/discount/update_discount_item
        """
        return await self.call_api(
            method="POST",
            path="/api/v2/discount/update_discount_item",
            shop_id=str(shop_id),
            body={
                "discount_id": int(discount_id),
                "item_list": item_list,
            },
        )

    async def delete_discount_item(
        self,
        shop_id: str,
        discount_id: int,
        item_id: int,
        model_id: Optional[int] = None,
    ) -> Dict[str, Any]:
        """
        Remove an item (or model) from a Shopee discount campaign.
        Endpoint: POST /api/v2/discount/delete_discount_item
        """
        body: Dict[str, Any] = {
            "discount_id": int(discount_id),
            "item_id": int(item_id),
        }
        if model_id is not None:
            body["model_id"] = int(model_id)
        return await self.call_api(
            method="POST",
            path="/api/v2/discount/delete_discount_item",
            shop_id=str(shop_id),
            body=body,
        )

    async def end_discount(
        self,
        shop_id: str,
        discount_id: int,
    ) -> Dict[str, Any]:
        """
        Immediately stop an ongoing Shopee discount campaign.
        Endpoint: POST /api/v2/discount/end_discount
        """
        return await self.call_api(
            method="POST",
            path="/api/v2/discount/end_discount",
            shop_id=str(shop_id),
            body={"discount_id": int(discount_id)},
        )

    async def delete_discount(
        self,
        shop_id: str,
        discount_id: int,
    ) -> Dict[str, Any]:
        """
        Delete an upcoming Shopee discount campaign before it starts.
        Endpoint: POST /api/v2/discount/delete_discount
        """
        return await self.call_api(
            method="POST",
            path="/api/v2/discount/delete_discount",
            shop_id=str(shop_id),
            body={"discount_id": int(discount_id)},
        )


shopeemart_client = ShopeeMartClient()
