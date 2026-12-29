"""
Dedicated Shopee Open Platform API v2 Client for Shopee Mall (Standard Seller Shop, `SHOPEE`).

100% isolated from ShopeeMart (`app/modules/shopeemart/service.py`):
- Separate credentials store (`data/shopee_credentials.json`) & env vars (`SHOPEE_PARTNER_ID` / `SHOPEE_PARTNER_KEY`).
- Separate encrypted token cache (`data/shopee_tokens.json` + `channels.config` for `code='SHOPEE'`).
- Dedicated PostgreSQL AUTOCOMMIT advisory lock (`20261214`) for multi-worker OAuth refresh.
- Supports standard Seller Shop APIs (no Mart/Outlet split): Catalog, Price, Stock (single & multi-warehouse),
  Orders, Logistics Ship & AWB PDF, Discounts, and Returns.
"""

from __future__ import annotations

import asyncio
from datetime import datetime, timezone
import hashlib
import hmac
import json
import logging
from pathlib import Path
import re
import time
from typing import Any, Dict, List, Optional, Tuple
from urllib.parse import quote
import httpx
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.orm.attributes import flag_modified

from app.core.config import get_settings
from app.core.crypto import decrypt_secret, encrypt_secret, write_restricted_json
from app.core.database import AsyncSessionLocal, pg_advisory_lock

logger = logging.getLogger("naman_portal.modules.shopee.client")

SHOPEE_TOKEN_STORE_PATH = Path("data/shopee_tokens.json")
SHOPEE_CREDENTIALS_STORE_PATH = Path("data/shopee_credentials.json")
SHOPEE_TOKEN_REFRESH_ADVISORY_LOCK_KEY = 20261214


def _redact_url_secrets(raw_text: str) -> str:
    if not raw_text:
        return raw_text
    return re.sub(
        r"(\b(?:access_token|sign)=)[^&\s'\"]+",
        r"\1[REDACTED]",
        str(raw_text),
        flags=re.IGNORECASE,
    )


class ShopeeAPIError(RuntimeError):
    """Shopee Open Platform v2 error preserving business code and per-item failure details."""

    def __init__(
        self,
        message: str,
        *,
        error_code: str = "",
        api_message: str = "",
        status_code: int = 200,
        failure_list: Optional[List[Dict[str, Any]]] = None,
        raw_response: Optional[Dict[str, Any]] = None,
    ) -> None:
        super().__init__(message)
        self.error_code = error_code
        self.api_message = api_message
        self.status_code = status_code
        self.failure_list = failure_list or []
        self.raw_response = raw_response


class ShopeeMallClient:
    """Async HTTP Client for standard Shopee Mall Seller Shop via Shopee Open Platform API v2."""

    @staticmethod
    def _sanitize_shop_id(val: Optional[Any]) -> str:
        if val is None:
            return ""
        s = str(val).strip()
        if not s or s.startswith("your_") or not s.isdigit():
            return ""
        return s

    def __init__(self) -> None:
        cfg = get_settings()
        self.base_url: str = str(getattr(cfg, "SHOPEE_BASE_URL", "https://partner.shopeemobile.com")).rstrip("/")
        self.partner_id: str = str(getattr(cfg, "SHOPEE_PARTNER_ID", "") or "").strip()
        self.partner_key: str = str(getattr(cfg, "SHOPEE_PARTNER_KEY", "") or "").strip()
        self.default_shop_id: str = self._sanitize_shop_id(getattr(cfg, "SHOPEE_SHOP_ID", ""))
        self._token_cache: Dict[str, Dict[str, Any]] = {}
        self._http_client: Optional[httpx.AsyncClient] = None
        self._load_credentials()
        self._load_token_cache()

    def _get_http_client(self) -> httpx.AsyncClient:
        if self._http_client is None or self._http_client.is_closed:
            self._http_client = httpx.AsyncClient(timeout=20.0)
        return self._http_client

    async def close(self) -> None:
        if self._http_client is not None and not self._http_client.is_closed:
            await self._http_client.aclose()
            self._http_client = None

    @staticmethod
    def _encrypt_token_entry(entry: Dict[str, Any]) -> Dict[str, Any]:
        out = dict(entry)
        for field in ("access_token", "refresh_token"):
            if out.get(field):
                out[field] = encrypt_secret(str(out[field]))
        return out

    @staticmethod
    def _decrypt_token_entry(entry: Dict[str, Any]) -> Dict[str, Any]:
        out = dict(entry)
        for field in ("access_token", "refresh_token"):
            if out.get(field):
                out[field] = decrypt_secret(str(out[field]))
        return out

    def _load_credentials(self) -> None:
        cfg = get_settings()
        env_pid = str(getattr(cfg, "SHOPEE_PARTNER_ID", "") or "").strip()
        env_key = str(getattr(cfg, "SHOPEE_PARTNER_KEY", "") or "").strip()
        env_sid = self._sanitize_shop_id(getattr(cfg, "SHOPEE_SHOP_ID", ""))
        env_url = str(getattr(cfg, "SHOPEE_BASE_URL", "") or "").strip().rstrip("/")
        if env_pid and not self.partner_id:
            self.partner_id = env_pid
        if env_key and not self.partner_key:
            self.partner_key = env_key
        if env_sid and not self.default_shop_id:
            self.default_shop_id = env_sid
        if env_url and not self.base_url:
            self.base_url = env_url

        try:
            if SHOPEE_CREDENTIALS_STORE_PATH.exists():
                data = json.loads(SHOPEE_CREDENTIALS_STORE_PATH.read_text(encoding="utf-8"))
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
            logger.debug("Could not load Shopee Mall credentials file: %s", type(ex).__name__)

    def save_credentials(
        self,
        partner_id: str,
        partner_key: str,
        shop_id: Optional[str] = None,
        base_url: Optional[str] = None,
    ) -> None:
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
            write_restricted_json(SHOPEE_CREDENTIALS_STORE_PATH, payload)
        except Exception as ex:
            logger.warning("Failed to persist Shopee Mall credentials: %s", type(ex).__name__)

    def _load_token_cache(self) -> None:
        try:
            if SHOPEE_TOKEN_STORE_PATH.exists():
                raw = json.loads(SHOPEE_TOKEN_STORE_PATH.read_text(encoding="utf-8"))
                if isinstance(raw, dict):
                    self._token_cache = {
                        str(sid): self._decrypt_token_entry(entry)
                        for sid, entry in raw.items()
                        if isinstance(entry, dict)
                    }
        except Exception as ex:
            logger.debug("Could not load Shopee Mall token cache: %s", type(ex).__name__)

    def _write_token_cache_file(self) -> None:
        try:
            encrypted = {
                str(sid): self._encrypt_token_entry(entry)
                for sid, entry in self._token_cache.items()
                if isinstance(entry, dict)
            }
            write_restricted_json(SHOPEE_TOKEN_STORE_PATH, encrypted)
        except Exception as ex:
            logger.warning("Failed to write Shopee Mall token cache file: %s", type(ex).__name__)

    @property
    def is_configured(self) -> bool:
        self._load_credentials()
        pid = str(self.partner_id or "").strip()
        pkey = str(self.partner_key or "").strip()
        return bool(pid and pkey and pid.isdigit() and not pkey.startswith("your_"))

    def get_active_shop_id(self, preferred: Optional[str] = None) -> str:
        clean_pref = self._sanitize_shop_id(preferred)
        if clean_pref:
            return clean_pref
        if self.default_shop_id:
            return self.default_shop_id
        for sid, entry in self._token_cache.items():
            if isinstance(entry, dict) and not entry.get("unlinked") and entry.get("access_token"):
                return str(sid)
        return ""

    def has_valid_token(self, shop_id: Optional[str] = None) -> bool:
        sid = self.get_active_shop_id(shop_id)
        if not sid:
            return False
        entry = self._token_cache.get(sid)
        if not isinstance(entry, dict) or entry.get("unlinked"):
            return False
        tok = str(entry.get("access_token") or "").strip()
        exp = float(entry.get("expires_at") or 0.0)
        return bool(tok and exp > time.time())

    # ------------------------------------------------------------------
    # Signatures (Shopee Open Platform v2)
    # ------------------------------------------------------------------
    def generate_public_sign(self, path: str, timestamp: int) -> str:
        base_string = f"{self.partner_id}{path}{timestamp}"
        return hmac.new(
            self.partner_key.encode("utf-8"),
            base_string.encode("utf-8"),
            hashlib.sha256,
        ).hexdigest()

    def generate_shop_sign(
        self,
        path: str,
        timestamp: int,
        access_token: str,
        shop_id: str,
    ) -> str:
        base_string = f"{self.partner_id}{path}{timestamp}{access_token}{shop_id}"
        return hmac.new(
            self.partner_key.encode("utf-8"),
            base_string.encode("utf-8"),
            hashlib.sha256,
        ).hexdigest()

    def verify_webhook_signature(self, url: str, raw_body: bytes, received_signature: str) -> bool:
        if not self.is_configured or not received_signature:
            return False
        try:
            body_str = raw_body.decode("utf-8") if isinstance(raw_body, bytes) else str(raw_body)
            base_string = f"{url}|{body_str}"
            expected = hmac.new(
                self.partner_key.encode("utf-8"),
                base_string.encode("utf-8"),
                hashlib.sha256,
            ).hexdigest()
            return hmac.compare_digest(expected.lower(), str(received_signature).strip().lower())
        except Exception:
            return False

    # ------------------------------------------------------------------
    # DB Hydration & Persistence (isolated to Channel.code == "SHOPEE")
    # ------------------------------------------------------------------
    async def hydrate_from_db(self, db: AsyncSession) -> None:
        from app.models.channel import Channel

        ch = (
            await db.execute(select(Channel).where(Channel.code == "SHOPEE"))
        ).scalar_one_or_none()
        if ch is None or not isinstance(ch.config, dict):
            return
        cfg = ch.config
        if cfg.get("partner_id"):
            self.partner_id = str(cfg["partner_id"]).strip()
        if cfg.get("partner_key_enc"):
            try:
                self.partner_key = decrypt_secret(str(cfg["partner_key_enc"]))
            except Exception:
                pass
        if cfg.get("base_url"):
            self.base_url = str(cfg["base_url"]).rstrip("/")
        clean_default = self._sanitize_shop_id(cfg.get("default_shop_id"))
        if clean_default:
            self.default_shop_id = clean_default

        raw_tokens = cfg.get("shop_tokens")
        if isinstance(raw_tokens, dict):
            for sid, entry in raw_tokens.items():
                if not isinstance(entry, dict):
                    continue
                dec = self._decrypt_token_entry(entry)
                existing = self._token_cache.get(str(sid))
                if not existing or float(dec.get("expires_at") or 0) >= float(existing.get("expires_at") or 0):
                    self._token_cache[str(sid)] = dec

    async def persist_to_db(self, db: AsyncSession, *, commit: bool = True) -> None:
        from app.models.channel import Channel

        ch = (
            await db.execute(select(Channel).where(Channel.code == "SHOPEE"))
        ).scalar_one_or_none()
        if ch is None:
            return
        cfg = dict(ch.config or {})
        if self.partner_id:
            cfg["partner_id"] = self.partner_id
        if self.partner_key:
            cfg["partner_key_enc"] = encrypt_secret(self.partner_key)
        if self.base_url:
            cfg["base_url"] = self.base_url
        if self.default_shop_id:
            cfg["default_shop_id"] = self.default_shop_id
        cfg["shop_tokens"] = {
            str(sid): self._encrypt_token_entry(entry)
            for sid, entry in self._token_cache.items()
            if isinstance(entry, dict)
        }
        ch.config = cfg
        flag_modified(ch, "config")
        if commit:
            await db.commit()

    # ------------------------------------------------------------------
    # OAuth 2.0 Lifecycle
    # ------------------------------------------------------------------
    def get_authorization_url(self, redirect_url: str) -> Dict[str, Any]:
        if not self.is_configured:
            raise ValueError(
                "Chưa cấu hình Shopee Mall Partner ID / Partner Key (SHOPEE_PARTNER_ID, SHOPEE_PARTNER_KEY)."
            )
        path = "/api/v2/shop/auth_partner"
        ts = int(time.time())
        sign = self.generate_public_sign(path, ts)
        encoded_redirect = quote(redirect_url, safe="")
        auth_url = (
            f"{self.base_url}{path}"
            f"?partner_id={self.partner_id}"
            f"&timestamp={ts}"
            f"&sign={sign}"
            f"&redirect={encoded_redirect}"
        )
        return {
            "auth_url": auth_url,
            "redirect_url": redirect_url,
            "partner_id": self.partner_id,
            "is_live_credentials": True,
        }

    def generate_auth_url(self, redirect_url: str) -> str:
        """Backward-compatible wrapper returning the signed OAuth URL string."""
        return str(self.get_authorization_url(redirect_url)["auth_url"])

    async def get_access_token(
        self,
        code: str,
        shop_id: str,
        db: Optional[AsyncSession] = None,
    ) -> Dict[str, Any]:
        """Backward-compatible alias for `exchange_code_for_token`."""
        return await self.exchange_code_for_token(code=code, shop_id=shop_id, db=db)

    async def exchange_code_for_token(
        self,
        code: str,
        shop_id: str,
        db: Optional[AsyncSession] = None,
    ) -> Dict[str, Any]:
        if not self.is_configured:
            raise ValueError("Chưa cấu hình Shopee Mall Partner ID / Partner Key.")
        clean_sid = self._sanitize_shop_id(shop_id)
        if not clean_sid:
            raise ValueError("Thiếu shop_id hợp lệ từ Shopee OAuth callback.")

        path = "/api/v2/auth/token/get"
        ts = int(time.time())
        sign = self.generate_public_sign(path, ts)
        url = f"{self.base_url}{path}"
        params = {"partner_id": int(self.partner_id), "timestamp": ts, "sign": sign}
        body = {
            "code": str(code).strip(),
            "shop_id": int(clean_sid),
            "partner_id": int(self.partner_id),
        }
        client = self._get_http_client()
        resp = await client.post(url, params=params, json=body)
        data = resp.json()
        if resp.status_code >= 400 or data.get("error"):
            raise ShopeeAPIError(
                f"Shopee OAuth exchange failed: {data.get('error') or resp.status_code} - {data.get('message') or ''}",
                error_code=str(data.get("error") or ""),
                api_message=str(data.get("message") or ""),
                status_code=resp.status_code,
                raw_response=data,
            )

        expire_in = int(data.get("expire_in") or 14400)
        entry = {
            "access_token": str(data.get("access_token") or ""),
            "refresh_token": str(data.get("refresh_token") or ""),
            "expires_at": time.time() + max(60, expire_in - 120),
            "expire_in": expire_in,
            "shop_id": clean_sid,
            "unlinked": False,
            "updated_at": datetime.now(timezone.utc).isoformat(),
        }
        self._token_cache[clean_sid] = entry
        self.default_shop_id = clean_sid
        self._write_token_cache_file()
        if db is not None:
            await self.persist_to_db(db, commit=True)
        return entry

    async def _do_refresh_locked(
        self,
        shop_id: str,
        *,
        min_remaining_seconds: int = 300,
    ) -> Dict[str, Any]:
        # Re-hydrate from DB inside the lock so peer workers never rotate an already-rotated refresh_token
        try:
            async with AsyncSessionLocal() as db:
                await self.hydrate_from_db(db)
        except Exception:
            pass
        self._load_token_cache()

        entry = self._token_cache.get(shop_id) or {}
        if float(entry.get("expires_at") or 0.0) > (time.time() + min_remaining_seconds):
            return entry

        refresh_token = str(entry.get("refresh_token") or "").strip()
        if not refresh_token:
            raise ValueError(f"Shopee Mall shop {shop_id} chưa có refresh_token. Vui lòng ủy quyền OAuth lại.")

        path = "/api/v2/auth/access_token/get"
        ts = int(time.time())
        sign = self.generate_public_sign(path, ts)
        url = f"{self.base_url}{path}"
        params = {"partner_id": int(self.partner_id), "timestamp": ts, "sign": sign}
        body = {
            "refresh_token": refresh_token,
            "shop_id": int(shop_id),
            "partner_id": int(self.partner_id),
        }
        client = self._get_http_client()
        resp = await client.post(url, params=params, json=body)
        data = resp.json()
        if resp.status_code >= 400 or data.get("error"):
            err_code = str(data.get("error") or "")
            if "invalid_refresh_token" in err_code.lower() or "error_auth" in err_code.lower():
                entry["unlinked"] = True
                self._token_cache[shop_id] = entry
                self._write_token_cache_file()
            raise ShopeeAPIError(
                f"Shopee Mall refresh_token failed ({err_code}): {data.get('message') or ''}",
                error_code=err_code,
                api_message=str(data.get("message") or ""),
                status_code=resp.status_code,
                raw_response=data,
            )

        expire_in = int(data.get("expire_in") or 14400)
        new_entry = {
            "access_token": str(data.get("access_token") or ""),
            "refresh_token": str(data.get("refresh_token") or refresh_token),
            "expires_at": time.time() + max(60, expire_in - 120),
            "expire_in": expire_in,
            "shop_id": shop_id,
            "unlinked": False,
            "updated_at": datetime.now(timezone.utc).isoformat(),
        }
        self._token_cache[shop_id] = new_entry
        self._write_token_cache_file()
        try:
            async with AsyncSessionLocal() as db:
                await self.persist_to_db(db, commit=True)
        except Exception as db_ex:
            logger.warning("Could not persist refreshed Shopee Mall token to DB: %s", db_ex)
        return new_entry

    async def refresh_access_token(
        self,
        shop_id: Optional[str] = None,
        *,
        min_remaining_seconds: int = 300,
    ) -> Dict[str, Any]:
        if not self.is_configured:
            raise ValueError("Chưa cấu hình Shopee Mall Partner ID / Partner Key.")
        target_sid = self.get_active_shop_id(shop_id)
        if not target_sid:
            raise ValueError("Chưa có shop_id Shopee Mall được liên kết.")
        try:
            async with AsyncSessionLocal() as lock_session:
                async with pg_advisory_lock(
                    SHOPEE_TOKEN_REFRESH_ADVISORY_LOCK_KEY, lock_session, blocking=True
                ):
                    return await self._do_refresh_locked(
                        target_sid, min_remaining_seconds=min_remaining_seconds
                    )
        except (ValueError, ShopeeAPIError):
            raise
        except Exception:
            return await self._do_refresh_locked(
                target_sid, min_remaining_seconds=min_remaining_seconds
            )

    async def _ensure_access_token(self, shop_id: str) -> str:
        entry = self._token_cache.get(shop_id) or {}
        tok = str(entry.get("access_token") or "").strip()
        exp = float(entry.get("expires_at") or 0.0)
        if tok and exp > (time.time() + 120):
            return tok
        refreshed = await self.refresh_access_token(shop_id=shop_id, min_remaining_seconds=120)
        return str(refreshed.get("access_token") or "")

    # ------------------------------------------------------------------
    # Generic Signed Shop API Caller (429 pacing & 401 refresh retry)
    # ------------------------------------------------------------------
    async def call_api(
        self,
        method: str,
        path: str,
        *,
        shop_id: Optional[str] = None,
        params: Optional[Dict[str, Any]] = None,
        body: Optional[Dict[str, Any]] = None,
        expect_bytes: bool = False,
        max_retries: int = 2,
    ) -> Any:
        if not self.is_configured:
            raise ValueError("Shopee Mall API chưa được cấu hình (SHOPEE_PARTNER_ID / SHOPEE_PARTNER_KEY).")
        target_sid = self.get_active_shop_id(shop_id)
        if not target_sid:
            raise ValueError("Chưa có shop_id Shopee Mall nào được ủy quyền.")

        client = self._get_http_client()
        method_u = method.upper()
        last_exc: Optional[Exception] = None

        for attempt in range(max_retries + 1):
            access_token = await self._ensure_access_token(target_sid)
            ts = int(time.time())
            sign = self.generate_shop_sign(path, ts, access_token, target_sid)
            query: Dict[str, Any] = {
                "partner_id": int(self.partner_id),
                "timestamp": ts,
                "access_token": access_token,
                "shop_id": int(target_sid),
                "sign": sign,
            }
            if params:
                query.update({k: v for k, v in params.items() if v is not None})

            url = f"{self.base_url}{path}"
            try:
                resp = await client.request(
                    method_u,
                    url,
                    params=query,
                    json=body if method_u in ("POST", "PUT", "PATCH") else None,
                )
            except (httpx.TimeoutException, httpx.TransportError) as net_ex:
                last_exc = net_ex
                if attempt < max_retries:
                    await asyncio.sleep(0.5 * (2 ** attempt))
                    continue
                raise ShopeeAPIError(
                    f"Shopee Mall network error [{path}]: {_redact_url_secrets(str(net_ex))}",
                    error_code="network_error",
                    status_code=503,
                ) from net_ex

            if resp.status_code == 429 and attempt < max_retries:
                await asyncio.sleep(1.0 * (attempt + 1))
                continue

            if expect_bytes:
                ctype = (resp.headers.get("content-type") or "").lower()
                if resp.status_code == 200 and ("pdf" in ctype or resp.content.startswith(b"%PDF")):
                    return resp.content
                try:
                    data = resp.json()
                except Exception:
                    raise ShopeeAPIError(
                        f"Shopee Mall PDF download failed (HTTP {resp.status_code})",
                        status_code=resp.status_code,
                    )
            else:
                try:
                    data = resp.json()
                except Exception:
                    raise ShopeeAPIError(
                        f"Shopee Mall non-JSON response (HTTP {resp.status_code}) at {path}",
                        status_code=resp.status_code,
                    )

            err_code = str(data.get("error") or "").strip()
            err_msg = str(data.get("message") or "").strip()
            if resp.status_code == 403 or "invalid_access_token" in err_code.lower() or "error_auth" in err_code.lower():
                if attempt == 0:
                    await self.refresh_access_token(shop_id=target_sid, min_remaining_seconds=999999)
                    continue

            if resp.status_code >= 400 or err_code:
                resp_body = data.get("response") if isinstance(data.get("response"), dict) else {}
                fail_list = resp_body.get("failure_list") or resp_body.get("result_list") or []
                raise ShopeeAPIError(
                    f"Shopee Mall API Error [{err_code or resp.status_code}] at {path}: {_redact_url_secrets(err_msg)}",
                    error_code=err_code,
                    api_message=err_msg,
                    status_code=resp.status_code,
                    failure_list=fail_list if isinstance(fail_list, list) else [],
                    raw_response=data,
                )

            return data

        raise ShopeeAPIError(f"Shopee Mall API failed after retries [{path}]: {last_exc}")

    # ------------------------------------------------------------------
    # Shop & Warehouse
    # ------------------------------------------------------------------
    async def get_shop_info(self, shop_id: Optional[str] = None) -> Dict[str, Any]:
        return await self.call_api("GET", "/api/v2/shop/get_shop_info", shop_id=shop_id)

    async def get_warehouse_detail(self, shop_id: Optional[str] = None) -> Dict[str, Any]:
        return await self.call_api("GET", "/api/v2/shop/get_warehouse_detail", shop_id=shop_id)

    # ------------------------------------------------------------------
    # Catalog, Price & Stock (Standard Seller Shop)
    # ------------------------------------------------------------------
    async def get_item_list(
        self,
        *,
        offset: int = 0,
        page_size: int = 100,
        item_status: str = "NORMAL",
        shop_id: Optional[str] = None,
    ) -> Dict[str, Any]:
        return await self.call_api(
            "GET",
            "/api/v2/product/get_item_list",
            shop_id=shop_id,
            params={
                "offset": offset,
                "page_size": max(1, min(100, int(page_size))),
                "item_status": item_status,
            },
        )

    async def get_item_base_info(
        self,
        item_id_list: List[int],
        *,
        shop_id: Optional[str] = None,
    ) -> Dict[str, Any]:
        ids_csv = ",".join(str(int(i)) for i in item_id_list[:50])
        return await self.call_api(
            "GET",
            "/api/v2/product/get_item_base_info",
            shop_id=shop_id,
            params={"item_id_list": ids_csv},
        )

    async def get_model_list(self, item_id: int, *, shop_id: Optional[str] = None) -> Dict[str, Any]:
        return await self.call_api(
            "GET",
            "/api/v2/product/get_model_list",
            shop_id=shop_id,
            params={"item_id": int(item_id)},
        )

    async def update_price(
        self,
        item_id: int,
        price_list: List[Dict[str, Any]],
        *,
        shop_id: Optional[str] = None,
    ) -> Dict[str, Any]:
        """Update item/model original_price on standard Shopee Seller Shop."""
        return await self.call_api(
            "POST",
            "/api/v2/product/update_price",
            shop_id=shop_id,
            body={"item_id": int(item_id), "price_list": price_list},
        )

    async def update_stock(
        self,
        item_id: int,
        stock_list: List[Dict[str, Any]],
        *,
        shop_id: Optional[str] = None,
    ) -> Dict[str, Any]:
        """Update item/model seller_stock (supports optional location_id for Multi-Warehouse)."""
        return await self.call_api(
            "POST",
            "/api/v2/product/update_stock",
            shop_id=shop_id,
            body={"item_id": int(item_id), "stock_list": stock_list},
        )

    async def unlist_item(
        self,
        item_list: List[Dict[str, Any]],
        *,
        shop_id: Optional[str] = None,
    ) -> Dict[str, Any]:
        return await self.call_api(
            "POST",
            "/api/v2/product/unlist_item",
            shop_id=shop_id,
            body={"item_list": item_list},
        )

    # ------------------------------------------------------------------
    # Orders, Logistics & AWB PDF
    # ------------------------------------------------------------------
    async def get_order_list(
        self,
        *,
        time_from: int,
        time_to: int,
        time_range_field: str = "update_time",
        page_size: int = 50,
        order_status: Optional[str] = None,
        cursor: Optional[str] = None,
        response_optional_fields: Optional[str] = "order_status",
        shop_id: Optional[str] = None,
    ) -> Dict[str, Any]:
        params: Dict[str, Any] = {
            "time_range_field": time_range_field,
            "time_from": int(time_from),
            "time_to": int(time_to),
            "page_size": max(1, min(100, int(page_size))),
        }
        if order_status:
            params["order_status"] = order_status
        if cursor:
            params["cursor"] = str(cursor)
        if response_optional_fields:
            params["response_optional_fields"] = response_optional_fields
        return await self.call_api("GET", "/api/v2/order/get_order_list", shop_id=shop_id, params=params)

    async def get_order_detail(
        self,
        order_sn_list: List[str],
        *,
        shop_id: Optional[str] = None,
    ) -> Dict[str, Any]:
        sns_csv = ",".join(str(s).strip() for s in order_sn_list[:50] if str(s).strip())
        return await self.call_api(
            "GET",
            "/api/v2/order/get_order_detail",
            shop_id=shop_id,
            params={
                "order_sn_list": sns_csv,
                "response_optional_fields": (
                    "recipient_address,item_list,total_amount,buyer_user,"
                    "cancel_reason,shipping_carrier,cod,package_list,pay_time,payment_method"
                ),
            },
        )

    async def get_shipping_parameter(self, order_sn: str, *, shop_id: Optional[str] = None) -> Dict[str, Any]:
        return await self.call_api(
            "GET",
            "/api/v2/logistics/get_shipping_parameter",
            shop_id=shop_id,
            params={"order_sn": order_sn},
        )

    async def ship_order(self, order_sn: str, *, shop_id: Optional[str] = None) -> Dict[str, Any]:
        ship_body: Dict[str, Any] = {"order_sn": order_sn}
        try:
            param_resp = await self.get_shipping_parameter(order_sn, shop_id=shop_id)
            info = param_resp.get("response") or {}
            needed = info.get("info_needed") or {}
            if needed.get("pickup"):
                pickup_info = info.get("pickup") or {}
                addr_list = pickup_info.get("address_list") or []
                if addr_list and isinstance(addr_list[0], dict):
                    addr = addr_list[0]
                    pickup_payload: Dict[str, Any] = {"address_id": addr.get("address_id")}
                    slots = addr.get("time_slot_list") or []
                    if slots and isinstance(slots[0], dict) and slots[0].get("pickup_time_id"):
                        pickup_payload["pickup_time_id"] = slots[0]["pickup_time_id"]
                    ship_body["pickup"] = pickup_payload
            elif needed.get("dropoff"):
                ship_body["dropoff"] = {}
        except Exception as ex:
            logger.info("Shopee Mall get_shipping_parameter fallback for %s: %s", order_sn, ex)
            ship_body.setdefault("dropoff", {})

        return await self.call_api("POST", "/api/v2/logistics/ship_order", shop_id=shop_id, body=ship_body)

    async def get_tracking_number(self, order_sn: str, *, shop_id: Optional[str] = None) -> Dict[str, Any]:
        return await self.call_api(
            "GET",
            "/api/v2/logistics/get_tracking_number",
            shop_id=shop_id,
            params={"order_sn": order_sn},
        )

    async def fetch_or_create_shipping_document_pdf(
        self,
        order_sn: str,
        *,
        shop_id: Optional[str] = None,
        document_type: str = "THERMAL_AIR_WAYBILL",
        package_number: Optional[str] = None,
    ) -> Tuple[bytes, str]:
        order_entry: Dict[str, Any] = {"order_sn": order_sn}
        if package_number:
            order_entry["package_number"] = package_number

        # 1. Try direct download first if already created
        try:
            pdf = await self.call_api(
                "POST",
                "/api/v2/logistics/download_shipping_document",
                shop_id=shop_id,
                body={"shipping_document_type": document_type, "order_list": [order_entry]},
                expect_bytes=True,
            )
            return pdf, document_type
        except Exception:
            pass

        # 2. Fetch tracking number & create shipping document task
        tracking_no: Optional[str] = None
        try:
            tr = await self.get_tracking_number(order_sn, shop_id=shop_id)
            tracking_no = (tr.get("response") or {}).get("tracking_number")
        except Exception:
            pass

        create_entry = dict(order_entry)
        create_entry["shipping_document_type"] = document_type
        if tracking_no:
            create_entry["tracking_number"] = tracking_no

        await self.call_api(
            "POST",
            "/api/v2/logistics/create_shipping_document",
            shop_id=shop_id,
            body={"order_list": [create_entry]},
        )

        # 3. Poll document readiness briefly then download
        for _ in range(5):
            await asyncio.sleep(0.7)
            try:
                res = await self.call_api(
                    "POST",
                    "/api/v2/logistics/get_shipping_document_result",
                    shop_id=shop_id,
                    body={"order_list": [{**order_entry, "shipping_document_type": document_type}]},
                )
                rlist = (res.get("response") or {}).get("result_list") or []
                if rlist and str(rlist[0].get("status") or "").upper() == "READY":
                    break
            except Exception:
                pass

        pdf = await self.call_api(
            "POST",
            "/api/v2/logistics/download_shipping_document",
            shop_id=shop_id,
            body={"shipping_document_type": document_type, "order_list": [order_entry]},
            expect_bytes=True,
        )
        return pdf, document_type

    async def cancel_order(
        self,
        order_sn: str,
        *,
        cancel_reason: str = "OUT_OF_STOCK",
        item_list: Optional[List[Dict[str, Any]]] = None,
        shop_id: Optional[str] = None,
    ) -> Dict[str, Any]:
        body: Dict[str, Any] = {"order_sn": order_sn, "cancel_reason": cancel_reason}
        if item_list:
            body["item_list"] = item_list
        return await self.call_api("POST", "/api/v2/order/cancel_order", shop_id=shop_id, body=body)

    async def handle_buyer_cancellation(
        self,
        order_sn: str,
        *,
        operation: str = "ACCEPT",
        shop_id: Optional[str] = None,
    ) -> Dict[str, Any]:
        return await self.call_api(
            "POST",
            "/api/v2/order/handle_buyer_cancellation",
            shop_id=shop_id,
            body={"order_sn": order_sn, "operation": operation},
        )

    # ------------------------------------------------------------------
    # Promotions (v2.discount.*) & Returns (v2.returns.*)
    # ------------------------------------------------------------------
    async def get_discount_list(
        self,
        *,
        discount_status: str = "all",
        page_no: int = 1,
        page_size: int = 100,
        shop_id: Optional[str] = None,
    ) -> Dict[str, Any]:
        return await self.call_api(
            "GET",
            "/api/v2/discount/get_discount_list",
            shop_id=shop_id,
            params={"discount_status": discount_status, "page_no": page_no, "page_size": page_size},
        )

    async def get_discount(
        self,
        discount_id: int,
        *,
        page_no: int = 1,
        page_size: int = 100,
        shop_id: Optional[str] = None,
    ) -> Dict[str, Any]:
        return await self.call_api(
            "GET",
            "/api/v2/discount/get_discount",
            shop_id=shop_id,
            params={"discount_id": int(discount_id), "page_no": page_no, "page_size": page_size},
        )

    async def add_discount(
        self,
        *,
        discount_name: str,
        start_time: int,
        end_time: int,
        shop_id: Optional[str] = None,
    ) -> Dict[str, Any]:
        return await self.call_api(
            "POST",
            "/api/v2/discount/add_discount",
            shop_id=shop_id,
            body={
                "discount_name": discount_name[:100],
                "start_time": int(start_time),
                "end_time": int(end_time),
            },
        )

    async def add_discount_item(
        self,
        *,
        discount_id: int,
        item_list: List[Dict[str, Any]],
        shop_id: Optional[str] = None,
    ) -> Dict[str, Any]:
        return await self.call_api(
            "POST",
            "/api/v2/discount/add_discount_item",
            shop_id=shop_id,
            body={"discount_id": int(discount_id), "item_list": item_list},
        )

    async def update_discount_item(
        self,
        *,
        discount_id: int,
        item_list: List[Dict[str, Any]],
        shop_id: Optional[str] = None,
    ) -> Dict[str, Any]:
        return await self.call_api(
            "POST",
            "/api/v2/discount/update_discount_item",
            shop_id=shop_id,
            body={"discount_id": int(discount_id), "item_list": item_list},
        )

    async def end_discount(self, discount_id: int, *, shop_id: Optional[str] = None) -> Dict[str, Any]:
        return await self.call_api(
            "POST",
            "/api/v2/discount/end_discount",
            shop_id=shop_id,
            body={"discount_id": int(discount_id)},
        )

    async def get_return_list(
        self,
        *,
        page_no: int = 0,
        page_size: int = 20,
        shop_id: Optional[str] = None,
    ) -> Dict[str, Any]:
        return await self.call_api(
            "GET",
            "/api/v2/returns/get_return_list",
            shop_id=shop_id,
            params={"page_no": page_no, "page_size": page_size},
        )

    async def get_return_detail(self, return_sn: str, *, shop_id: Optional[str] = None) -> Dict[str, Any]:
        return await self.call_api(
            "GET",
            "/api/v2/returns/get_return_detail",
            shop_id=shop_id,
            params={"return_sn": return_sn},
        )


shopee_mall_client = ShopeeMallClient()
