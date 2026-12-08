import asyncio
import logging
import time
from typing import Any, Dict, List, Optional, Tuple
from urllib.parse import quote
import httpx

from app.core.config import get_settings
from app.core.exceptions import ExternalChannelError, ValidationError

logger = logging.getLogger("naman_portal.modules.grabmart")
settings = get_settings()

_TRANSIENT_HTTP_ERRORS = (
    httpx.ConnectError,
    httpx.TimeoutException,
    httpx.NetworkError,
    httpx.RemoteProtocolError,
)
_TRANSIENT_RETRY_DELAYS = (0.5, 1.2)

GRABMART_EDIT_ERROR_MESSAGES: Dict[str, str] = {
    "nothing changed": "Không có thay đổi nào so với đơn hàng hiện tại trên GrabMart.",
    "can't remove all items": "Không thể xóa toàn bộ sản phẩm trong đơn GrabMart (phải còn ít nhất 1 món).",
    "order detail abnormal": "Thông tin chi tiết đơn hàng trên GrabMart không hợp lệ hoặc bất thường.",
    "not editable": "Đơn hàng GrabMart này hiện không ở trạng thái cho phép chỉnh sửa (hoặc đã vượt giới hạn số lần sửa / loại đơn không hỗ trợ).",
    "recalculate failed": "GrabMart không thể tính lại giá đơn hàng sau khi chỉnh sửa.",
    "submit edit failed": "GrabMart từ chối lưu chỉnh sửa đơn hàng, vui lòng kiểm tra lại giỏ hàng.",
    "get merchant failed": "Không lấy được thông tin cửa hàng đối tác trên GrabMart.",
    "exceed basket limit": "Giá trị đơn hàng sau chỉnh sửa vượt quá hạn mức giỏ hàng cho phép của GrabMart.",
    "exceed price increase limit": "Giá trị đơn hàng tăng vượt quá ngưỡng cho phép của GrabMart.",
    "negative weight": "Khối lượng điều chỉnh không được âm.",
    "parameters must include all items": "Payload gửi GrabMart phải bao gồm đầy đủ tất cả sản phẩm gốc của đơn.",
    "fraud check error": "Yêu cầu sửa đơn không vượt qua kiểm tra an toàn giao dịch của GrabMart.",
    "externalitemid not supported for this status": "Trạng thái món này không hỗ trợ dùng mã SKU nội bộ (isExternalItemID).",
    "externalitemid inactive or out of selling time": "Sản phẩm thay thế hiện đang tắt bán hoặc ngoài khung giờ bán trên GrabMart.",
    "added item invalid": "Món thay thế thêm mới không hợp lệ trên thực đơn GrabMart (hoặc chứa modifier chưa được hỗ trợ).",
}


class GrabMartClient:
    """HTTP Client for GrabMart Partner POS API v1.1.3."""

    def __init__(self):
        base = settings.GRABMART_BASE_URL.rstrip("/")
        if not base.endswith("/grabmart") and not base.endswith("/grabmart-sandbox"):
            base = f"{base}/grabmart"
        self.base_url = base
        self.client_id = settings.GRABMART_CLIENT_ID
        self.client_secret = settings.GRABMART_CLIENT_SECRET
        self.oauth_url = getattr(settings, "GRABMART_OAUTH_URL", "https://api.grab.com/grabid/v1/oauth2/token")
        self._cached_token: Optional[str] = None
        self._token_expires_at: float = 0
        self._http_client: Optional[httpx.AsyncClient] = None
        self._campaign_locks: Dict[Tuple[int, str], asyncio.Lock] = {}

    def _get_campaign_lock(self, merchant_id: str) -> asyncio.Lock:
        """Serialize campaign mutations per (running_loop, merchantID) as required by GrabMart."""
        try:
            loop_id = id(asyncio.get_running_loop())
        except RuntimeError:
            loop_id = 0
        key = (loop_id, str(merchant_id or "_global").strip() or "_global")
        lock = self._campaign_locks.get(key)
        if lock is None:
            lock = asyncio.Lock()
            self._campaign_locks[key] = lock
        return lock

    def _get_http_client(self) -> httpx.AsyncClient:
        if self._http_client is None or self._http_client.is_closed:
            self._http_client = httpx.AsyncClient(timeout=15.0)
        return self._http_client

    async def close(self) -> None:
        if self._http_client is not None and not self._http_client.is_closed:
            await self._http_client.aclose()
            self._http_client = None

    @property
    def is_configured(self) -> bool:
        """Check if GrabMart API credentials are valid non-placeholder values."""
        return bool(
            self.client_id
            and self.client_secret
            and "your_grab" not in self.client_id
            and "your_grab" not in self.client_secret
        )

    async def get_access_token(self) -> str:
        """Fetch or return cached OAuth2 Bearer token using Client Credentials Grant."""
        now = time.time()
        if self._cached_token and now < (self._token_expires_at - 60):
            return self._cached_token

        if not self.is_configured:
            logger.info("GrabMart credentials not configured or sandbox mode. Using simulated token.")
            self._cached_token = "mock_grabmart_pos_token"
            self._token_expires_at = now + 3600
            return self._cached_token

        token_url = self.oauth_url
        payload = {
            "client_id": self.client_id,
            "client_secret": self.client_secret,
            "grant_type": "client_credentials",
            "scope": settings.GRABMART_SCOPE,
        }

        client = self._get_http_client()
        max_attempts = len(_TRANSIENT_RETRY_DELAYS) + 1
        for attempt in range(max_attempts):
            try:
                resp = await client.post(token_url, json=payload, timeout=10.0)
                resp.raise_for_status()
                data = resp.json()
                self._cached_token = data["access_token"]
                self._token_expires_at = now + data.get("expires_in", 3600)
                return self._cached_token
            except _TRANSIENT_HTTP_ERRORS as ex:
                if attempt < max_attempts - 1:
                    delay = _TRANSIENT_RETRY_DELAYS[attempt]
                    logger.warning(
                        f"GrabMart transient OAuth error ({type(ex).__name__}: {ex}); retrying in {delay}s..."
                    )
                    await asyncio.sleep(delay)
                    continue
                logger.error(f"Failed to fetch GrabMart OAuth token: {str(ex)}")
                raise
            except Exception as ex:
                logger.error(f"Failed to fetch GrabMart OAuth token: {str(ex)}")
                raise

    async def call_api(
        self,
        method: str,
        endpoint: str,
        body: Optional[Dict[str, Any]] = None,
        params: Optional[Any] = None,
    ) -> Dict[str, Any]:
        """Send authenticated request with Bearer token to GrabMart API."""
        if not self.is_configured:
            logger.info(
                f"[SIMULATION] GrabMart API call: {method} {endpoint} | Params: {params} | Body: {body}"
            )
            return {"simulated": True, "status": "OK", "endpoint": endpoint}

        token = await self.get_access_token()
        url = f"{self.base_url}{endpoint}"
        headers = {
            "Authorization": f"Bearer {token}",
            "Content-Type": "application/json",
        }

        client = self._get_http_client()
        max_attempts = len(_TRANSIENT_RETRY_DELAYS) + 1
        for attempt in range(max_attempts):
            try:
                resp = await client.request(
                    method=method,
                    url=url,
                    headers=headers,
                    json=body,
                    params=params,
                    timeout=15.0,
                )
                resp.raise_for_status()
                return resp.json() if resp.content else {}
            except httpx.HTTPStatusError as ex:
                err_detail = ex.response.text
                logger.error(f"GrabMart API Error [{ex.response.status_code}] on {method} {url}: {err_detail}")
                raise
            except _TRANSIENT_HTTP_ERRORS as ex:
                if attempt < max_attempts - 1:
                    delay = _TRANSIENT_RETRY_DELAYS[attempt]
                    logger.warning(
                        f"GrabMart transient network error on {method} {endpoint} ({type(ex).__name__}: {ex}); retrying in {delay}s..."
                    )
                    await asyncio.sleep(delay)
                    continue
                raise

    # ==========================================================================
    # 1. Menu & Catalog Management
    # ==========================================================================

    async def notify_menu_update(self, merchant_id: str) -> Dict[str, Any]:
        """
        Notify GrabMart that the merchant menu has been updated.
        Endpoint: POST /partner/v1/merchant/menu/notification
        """
        endpoint = "/partner/v1/merchant/menu/notification"
        payload = {"merchantID": merchant_id}
        return await self.call_api("POST", endpoint, body=payload)

    async def update_item_record(
        self,
        merchant_id: str,
        item_id: str,
        price: Optional[int] = None,
        available_status: str = "AVAILABLE",
        max_stock: int = 10,
    ) -> Dict[str, Any]:
        """
        Update a single item price, availability, or stock on GrabMart.
        Endpoint: PUT /partner/v1/menu
        """
        endpoint = "/partner/v1/menu"
        payload: Dict[str, Any] = {
            "merchantID": merchant_id,
            "field": "ITEM",
            "id": str(item_id),
            "availableStatus": available_status,
            "maxStock": max_stock if available_status == "AVAILABLE" else 0,
        }
        if price is not None:
            payload["price"] = int(price)
        return await self.call_api("PUT", endpoint, body=payload)

    async def batch_update_items(
        self,
        merchant_id: str,
        items: List[Dict[str, Any]],
    ) -> Dict[str, Any]:
        """
        Batch update item availability / stock.
        Iterates and updates items or calls batch endpoint.
        """
        results = []
        for itm in items:
            res = await self.update_item_record(
                merchant_id=merchant_id,
                item_id=str(itm.get("id") or itm.get("sku")),
                price=itm.get("price"),
                available_status=itm.get("availableStatus", "AVAILABLE"),
                max_stock=int(itm.get("maxStock", 10)),
            )
            results.append(res)
        return {"total_updated": len(results), "items": results}

    # ==========================================================================
    # 2. Order Lifecycle Actions (POS -> GrabMart)
    # ==========================================================================

    async def accept_or_reject_order(
        self,
        order_id: str,
        to_state: str = "Accepted",
    ) -> Dict[str, Any]:
        """
        Manually accept or reject an inbound order within 5 minutes.
        Endpoint: POST /partner/v1/order/prepare
        toState: "Accepted" | "Rejected"
        """
        endpoint = "/partner/v1/order/prepare"
        payload = {"orderID": str(order_id), "toState": to_state}
        return await self.call_api("POST", endpoint, body=payload)

    async def get_mart_categories(self, country_code: str = "VN") -> Dict[str, Any]:
        """Fetch official GrabMart product categories for the designated country."""
        endpoint = "/partner/v1/menu/categories"
        params = {"countryCode": country_code}
        return await self.call_api("GET", endpoint, params=params)

    async def mark_order_ready(self, order_id: str) -> Dict[str, Any]:
        """
        Notify GrabMart driver that the order items are packaged and ready for pickup.
        Endpoint: POST /partner/v1/orders/mark
        """
        endpoint = "/partner/v1/orders/mark"
        payload = {"orderID": str(order_id), "markStatus": 1}
        return await self.call_api("POST", endpoint, body=payload)

    async def check_cancelable(
        self,
        order_id: str,
        merchant_id: str,
    ) -> Dict[str, Any]:
        """
        Check if an order can still be cancelled on GrabMart.
        Endpoint: GET /partner/v1/order/cancelable
        """
        endpoint = "/partner/v1/order/cancelable"
        params = {"orderID": str(order_id), "merchantID": str(merchant_id)}
        return await self.call_api("GET", endpoint, params=params)

    async def cancel_order(
        self,
        order_id: str,
        merchant_id: str,
        cancel_code: int = 1001,
    ) -> Dict[str, Any]:
        """
        Cancel order on GrabMart with designated cancellation reason code.
        Endpoint: PUT /partner/v1/order/cancel
        cancelCode: 1001 (Out of stock), 1002 (Too busy), 1003 (Shop closed)
        """
        endpoint = "/partner/v1/order/cancel"
        payload = {
            "orderID": str(order_id),
            "merchantID": str(merchant_id),
            "cancelCode": cancel_code,
        }
        return await self.call_api("PUT", endpoint, body=payload)

    async def get_orders_by_ids(
        self,
        merchant_id: str,
        order_ids: List[str],
        batch_size: int = 10,
    ) -> List[Dict[str, Any]]:
        """
        Batch-fetch GrabMart order details by IDs.
        Endpoint: GET /partner/v1/orders?merchantID=...&orderIDs=...&orderIDs=...
        GrabMart rejects comma-separated orderIDs with 400 Invalid parameters; repeat the key per ID.
        """
        mid = str(merchant_id or "").strip()
        if not mid or not order_ids:
            return []

        deduped_ids: List[str] = []
        seen = set()
        for raw_id in order_ids:
            oid = str(raw_id or "").strip()
            if oid and oid not in seen:
                seen.add(oid)
                deduped_ids.append(oid)

        if not deduped_ids:
            return []

        chunk_len = max(1, min(int(batch_size or 10), 10))
        collected: List[Dict[str, Any]] = []
        for idx in range(0, len(deduped_ids), chunk_len):
            chunk = deduped_ids[idx : idx + chunk_len]
            params = [("merchantID", mid), *[("orderIDs", oid) for oid in chunk]]
            resp = await self.call_api("GET", "/partner/v1/orders", params=params)
            if isinstance(resp, dict) and isinstance(resp.get("orders"), list):
                for item in resp["orders"]:
                    if isinstance(item, dict):
                        collected.append(item)
        return collected

    async def edit_order(
        self,
        order_id: str,
        items: List[Dict[str, Any]],
        only_recalculate: bool = False,
    ) -> Dict[str, Any]:
        """
        Modify an active GrabMart order (update quantity/weight/price, delete items, or add replacement items).
        Endpoint: PUT /partner/v1/orders/{orderID}
        """
        safe_order_id = quote(str(order_id).strip(), safe="-_")
        endpoint = f"/partner/v1/orders/{safe_order_id}"
        payload = {
            "orderID": str(order_id),
            "items": items,
            "onlyRecalculate": bool(only_recalculate),
        }
        try:
            return await self.call_api("PUT", endpoint, body=payload)
        except httpx.HTTPStatusError as ex:
            status_code = ex.response.status_code if ex.response is not None else 502
            err_body: Dict[str, Any] = {}
            try:
                parsed = ex.response.json() if ex.response is not None else {}
                if isinstance(parsed, dict):
                    err_body = parsed
            except Exception:
                err_body = {}
            raw_msg = str(err_body.get("message") or err_body.get("reason") or (ex.response.text if ex.response is not None else str(ex))).strip()
            translated = GRABMART_EDIT_ERROR_MESSAGES.get(raw_msg.lower())
            if 400 <= status_code < 500:
                raise ValidationError(
                    translated or f"GrabMart từ chối chỉnh sửa đơn ({status_code}): {raw_msg}",
                    details={
                        "channel": "GRABMART",
                        "order_id": str(order_id),
                        "grab_status": status_code,
                        "grab_reason": err_body.get("reason"),
                        "grab_message": raw_msg,
                    },
                )
            raise ExternalChannelError(
                channel="GRABMART",
                message=f"Lỗi kết nối GrabMart khi chỉnh sửa đơn ({status_code}): {raw_msg}",
            )

    # ==========================================================================
    # 3. Campaign / Promotion Management (POS -> GrabMart)
    # ==========================================================================

    async def list_campaigns(self, merchant_id: str) -> Dict[str, Any]:
        """
        Retrieve ongoing and upcoming campaigns for a GrabMart store.
        Endpoint: GET /partner/v1/campaigns?merchantID={merchant_id}
        """
        mid = str(merchant_id or "").strip()
        resp = await self.call_api("GET", "/partner/v1/campaigns", params={"merchantID": mid})
        if isinstance(resp, dict) and resp.get("simulated") and "ongoing" not in resp:
            return {"ongoing": [], "upcoming": [], "simulated": True}
        return resp

    async def create_campaign(self, payload: Dict[str, Any]) -> Dict[str, Any]:
        """
        Create a GrabMart promotion campaign (serialized per merchantID).
        Endpoint: POST /partner/v1/campaigns
        """
        mid = str(payload.get("merchantID") or "").strip()
        async with self._get_campaign_lock(mid):
            resp = await self.call_api("POST", "/partner/v1/campaigns", body=payload)
            if isinstance(resp, dict) and resp.get("simulated") and not resp.get("id"):
                return {
                    "id": f"sim-grab-{mid or 'merchant'}-{int(time.time() * 1000)}",
                    "simulated": True,
                }
            return resp

    async def update_campaign(self, campaign_id: str, payload: Dict[str, Any]) -> Dict[str, Any]:
        """
        Update an upcoming GrabMart campaign (allowed only when startTime > now + 1h).
        Endpoint: PUT /partner/v1/campaigns/{campaign_id}
        """
        safe_id = quote(str(campaign_id or "").strip(), safe="-_")
        mid = str(payload.get("merchantID") or "").strip()
        async with self._get_campaign_lock(mid):
            return await self.call_api("PUT", f"/partner/v1/campaigns/{safe_id}", body=payload)

    async def delete_campaign(
        self,
        campaign_id: str,
        merchant_id: Optional[str] = None,
    ) -> Dict[str, Any]:
        """
        Delete/terminate a GrabMart campaign by ID (serialized per merchantID when given).
        Endpoint: DELETE /partner/v1/campaigns/{campaign_id}
        """
        safe_id = quote(str(campaign_id or "").strip(), safe="-_")
        lock_mid = str(merchant_id or "_global").strip() or "_global"
        async with self._get_campaign_lock(lock_mid):
            return await self.call_api("DELETE", f"/partner/v1/campaigns/{safe_id}")


grabmart_client = GrabMartClient()

