import json
import logging
import random
import time
from typing import Any, Dict, List, Optional
from urllib.parse import urlencode
import httpx

from app.core.config import get_settings
from app.core.security import generate_hmac_sha256, verify_hmac_sha256

logger = logging.getLogger("naman_portal.modules.shopeefood.service")
settings = get_settings()


class ShopeeFoodClient:
    """
    HTTP Client for Foody / ShopeeFood External S2S API Integration v7.0.2.
    Implements HMAC-SHA256 request signing and Foody protocol envelope.
    """

    def __init__(self):
        self.base_url = settings.SHOPEEFOOD_BASE_URL.rstrip("/")
        self.app_id = str(settings.SHOPEEFOOD_APP_ID)
        self.app_key = settings.SHOPEEFOOD_APP_KEY
        self._http_client: Optional[httpx.AsyncClient] = None

    def _get_http_client(self) -> httpx.AsyncClient:
        if self._http_client is None or self._http_client.is_closed:
            self._http_client = httpx.AsyncClient(timeout=15.0)
        return self._http_client

    async def close(self) -> None:
        if self._http_client is not None and not self._http_client.is_closed:
            await self._http_client.aclose()
            self._http_client = None

    def build_signature(self, method: str, full_url: str, body_str: str) -> str:
        """
        Generate HMAC-SHA256 signature according to Foody External API specs:
        base_string = f"{method}|{full_url}|{body_str}"
        Signature = HEX(HMAC-SHA256(Key=key.decode('hex'), Data=base_string))
        """
        base_string = f"{method.upper()}|{full_url}|{body_str}"
        return generate_hmac_sha256(self.app_key, base_string, is_hex_key=True)

    def verify_hmac_sha256(
        self,
        raw_body: Any,
        signature: str,
        method: str = "POST",
        full_url: Optional[str] = None,
        public_url: Optional[str] = None,
    ) -> bool:
        """
        Verify inbound ShopeeFood / Foody webhook HMAC-SHA256 signature.
        Strictly requires Foody canonical base_string (`METHOD|URL|BODY`).
        """
        if not signature:
            return False
        sig_clean = signature.replace("Signature ", "").strip()
        if not sig_clean:
            return False
        if not self.app_key or "your_" in str(self.app_key):
            return False

        body_str = (
            raw_body.decode("utf-8", errors="ignore")
            if isinstance(raw_body, (bytes, bytearray))
            else str(raw_body or "")
        )
        candidates: List[str] = []
        for url_candidate in (public_url, full_url):
            if url_candidate:
                msg = f"{method.upper()}|{url_candidate}|{body_str}"
                if msg not in candidates:
                    candidates.append(msg)

        if not candidates:
            return False

        for msg in candidates:
            if verify_hmac_sha256(self.app_key, msg, sig_clean, is_hex_key=True):
                return True
            if verify_hmac_sha256(self.app_key, msg, sig_clean, is_hex_key=False):
                return True
        return False

    def build_headers(self, method: str, full_url: str, body_json_str: str) -> Dict[str, str]:
        """Build standard Foody S2S request headers with Authorization signature."""
        signature = self.build_signature(method, full_url, body_json_str)
        request_id = str(random.randint(100000, 999999999))
        return {
            "Authorization": f"Signature {signature}",
            "X-Foody-App-Id": self.app_id,
            "X-Foody-Api-Version": "1",
            "X-Foody-Request-Id": request_id,
            "X-Foody-Country": settings.SHOPEEFOOD_COUNTRY,
            "X-Foody-Language": settings.SHOPEEFOOD_LANGUAGE,
            "Content-Type": "application/json",
        }

    async def call_api(
        self,
        method: str,
        endpoint: str,
        body: Optional[Dict[str, Any]] = None
    ) -> Dict[str, Any]:
        """Send authenticated signed request to Foody API."""
        full_url = f"{self.base_url}{endpoint}"
        body_str = json.dumps(body, separators=(",", ":")) if body is not None else ""
        headers = self.build_headers(method, full_url, body_str)

        client = self._get_http_client()
        try:
            response = await client.request(
                method=method.upper(),
                url=full_url,
                headers=headers,
                content=body_str.encode("utf-8") if body_str else None,
                timeout=15.0,
            )
            response.raise_for_status()
            res_data = response.json()
            logger.info(f"ShopeeFood API {method} {endpoint} -> {res_data.get('result', 'ok')}")
            return res_data
        except httpx.HTTPStatusError as err:
            logger.error(f"ShopeeFood API HTTP error {err.response.status_code}: {err.response.text}")
            return {"result": "error", "error": f"HTTP {err.response.status_code}: {err.response.text}"}
        except Exception as ex:
            logger.error(f"ShopeeFood API connection error: {str(ex)}")
            return {"result": "error", "error": str(ex)}

    async def notify_menu_sync(self, partner_restaurant_id: str) -> Dict[str, Any]:
        """
        Notify ShopeeFood to pull/refresh menu for a store.
        Endpoint: POST /s2s/menu/sync
        """
        return await self.call_api(
            method="POST",
            endpoint="/s2s/menu/sync",
            body={"partner_restaurant_id": str(partner_restaurant_id)}
        )

    async def update_dish_status(
        self,
        partner_restaurant_id: str,
        dishes: List[Dict[str, Any]]
    ) -> Dict[str, Any]:
        """
        Update availability status of dishes (Foody External API v7.0.2 DishStatus):
        - 1: AVAILABLE (active & sellable, also clears temporary out_of_service)
        - 2: OUT_OF_STOCK (temporary OOS; requires from_time & to_time YYYY-MM-DD HH:MM:SS)
        - 3: INACTIVE (disabled / is_active=False until explicitly re-enabled with status=1)
        Endpoint: POST /s2s/dish/set_statuses
        """
        return await self.call_api(
            method="POST",
            endpoint="/s2s/dish/set_statuses",
            body={
                "partner_restaurant_id": str(partner_restaurant_id),
                "dishes": dishes
            }
        )

    async def get_out_of_service(
        self,
        partner_restaurant_id: str,
        partner_dish_ids: List[str],
    ) -> Dict[str, Any]:
        """
        Retrieve temporary out-of-service windows for dishes on ShopeeFood.
        Endpoint: POST /s2s/dish/get_out_of_service
        """
        return await self.call_api(
            method="POST",
            endpoint="/s2s/dish/get_out_of_service",
            body={
                "partner_restaurant_id": str(partner_restaurant_id),
                "partner_dish_ids": [str(pid) for pid in partner_dish_ids],
            },
        )

    async def bulk_update_dishes(
        self,
        partner_restaurant_id: str,
        dishes: List[Dict[str, Any]],
    ) -> Dict[str, Any]:
        """
        Batch update dish prices/metadata on ShopeeFood.
        Endpoint: POST /s2s/dish/bulk_update
        """
        return await self.call_api(
            method="POST",
            endpoint="/s2s/dish/bulk_update",
            body={
                "partner_restaurant_id": str(partner_restaurant_id),
                "dishes": dishes,
            },
        )

    async def get_dishes(
        self,
        *,
        partner_restaurant_id: Optional[str] = None,
        restaurant_id: Optional[int] = None,
        partner_dish_group_id: Optional[str] = None,
    ) -> Dict[str, Any]:
        """
        Fetch full dish list for a ShopeeFood restaurant.
        Endpoint: GET /s2s/dish/get
        """
        params: Dict[str, Any] = {}
        if partner_restaurant_id is not None and str(partner_restaurant_id).strip():
            params["partner_restaurant_id"] = str(partner_restaurant_id).strip()
        if restaurant_id is not None:
            params["restaurant_id"] = int(restaurant_id)
        if partner_dish_group_id is not None and str(partner_dish_group_id).strip():
            params["partner_dish_group_id"] = str(partner_dish_group_id).strip()
        qs = urlencode(params)
        endpoint = f"/s2s/dish/get?{qs}" if qs else "/s2s/dish/get"
        return await self.call_api(method="GET", endpoint=endpoint)

    async def get_partner_id_mappings(self, *, restaurant_id: int) -> Dict[str, Any]:
        """
        Retrieve dish_id <-> partner_dish_id mappings for a ShopeeFood restaurant.
        Endpoint: GET /s2s/dish/get_partner_id_mappings
        """
        qs = urlencode({"restaurant_id": int(restaurant_id)})
        return await self.call_api(
            method="GET",
            endpoint=f"/s2s/dish/get_partner_id_mappings?{qs}",
        )

    async def update_partner_id_mappings(
        self,
        *,
        restaurant_id: int,
        dishes: List[Dict[str, Any]],
    ) -> Dict[str, Any]:
        """
        Update partner_dish_id mappings in-place without recreating dishes.
        Endpoint: POST /s2s/dish/update_partner_id_mappings
        """
        normalized = [
            {
                "dish_id": int(d["dish_id"]),
                "partner_dish_id": str(d["partner_dish_id"]).strip(),
            }
            for d in dishes
        ]
        return await self.call_api(
            method="POST",
            endpoint="/s2s/dish/update_partner_id_mappings",
            body={
                "restaurant_id": int(restaurant_id),
                "dishes": normalized,
            },
        )

    async def get_order_details(
        self,
        order_code: str,
        mark_as_received: Optional[int] = None,
        partner_restaurant_id: Optional[str] = None,
    ) -> Dict[str, Any]:
        """
        Retrieve full order details from Foody.
        Endpoint: POST /s2s/order/get_details
        """
        _ = partner_restaurant_id
        body: Dict[str, Any] = {"order_code": str(order_code)}
        if mark_as_received is not None:
            body["mark_as_received"] = int(mark_as_received)
        return await self.call_api(
            method="POST",
            endpoint="/s2s/order/get_details",
            body=body,
        )

    async def update_order_status(
        self,
        order_code: str,
        status: int,  # 0: CONFIRM, 2: OUT_OF_SERVICE (Cancel), etc.
        partner_restaurant_id: Optional[str] = None,
        reason_ids: Optional[List[int]] = None,
        merchant_note: Optional[str] = None,
        serial: Optional[str] = None,
    ) -> Dict[str, Any]:
        """
        Update merchant order status on ShopeeFood.
        Endpoint: POST /s2s/order/update
        Status codes:
        - 0: CONFIRM
        - 2: OUT_OF_SERVICE (Merchant requesting cancellation)
        """
        body: Dict[str, Any] = {
            "order_code": str(order_code),
            "status": status,
        }
        if serial:
            body["serial"] = serial
        if partner_restaurant_id:
            body["partner_restaurant_id"] = str(partner_restaurant_id)
        if merchant_note:
            body["merchant_note"] = merchant_note
        if reason_ids:
            body["cancel_reasons"] = {"reason_ids": reason_ids}

        return await self.call_api(
            method="POST",
            endpoint="/s2s/order/update",
            body=body
        )


shopeefood_client = ShopeeFoodClient()
