import asyncio
from datetime import datetime, timedelta, timezone
import logging
from typing import Any, Dict, List, Optional, Sequence
import httpx

from app.core.config import get_settings

logger = logging.getLogger("naman_portal.haravan.client")


class HaravanAPIError(Exception):
    """Raised when Haravan API returns a non-recoverable HTTP or network error."""

    def __init__(self, status_code: int, message: str, response_body: str = ""):
        super().__init__(message)
        self.status_code = int(status_code)
        self.message = str(message)
        self.response_body = str(response_body or "")


class HaravanClient:
    """
    Client bất đồng bộ (Async) tương tác với Haravan Omnichannel Orders API.
    Lấy danh sách đơn hàng đa kênh (Website Nam An, Shopee, Lazada, POS...).
    """

    def __init__(
        self,
        base_url: Optional[str] = None,
        token: Optional[str] = None,
        timeout: float = 30.0,
    ):
        settings = get_settings()
        self.base_url = (base_url or settings.HARAVAN_BASE_URL).rstrip("/")
        self.token = token or settings.HARAVAN_TOKEN
        self.timeout = timeout
        self._http_client: Optional[httpx.AsyncClient] = None

    def _get_http_client(self) -> httpx.AsyncClient:
        if self._http_client is None or self._http_client.is_closed:
            self._http_client = httpx.AsyncClient(timeout=self.timeout)
        return self._http_client

    async def close(self) -> None:
        if self._http_client is not None and not self._http_client.is_closed:
            await self._http_client.aclose()
            self._http_client = None

    @property
    def headers(self) -> Dict[str, str]:
        return {
            "Authorization": f"Bearer {self.token}",
            "Content-Type": "application/json",
            "Accept": "application/json",
        }

    async def check_connection(self) -> Dict[str, Any]:
        """Kiểm tra tính hợp lệ của token và kết nối tới Haravan API."""
        url = f"{self.base_url}/orders.json"
        try:
            client = self._get_http_client()
            res = await client.get(url, headers=self.headers, params={"limit": 1}, timeout=10.0)
            if res.status_code == 200:
                data = res.json()
                orders = data.get("orders", [])
                return {
                    "connected": True,
                    "status_code": 200,
                    "sample_order_count": len(orders),
                    "message": "Kết nối Haravan Omnichannel API thành công.",
                }
            elif res.status_code == 401:
                return {
                    "connected": False,
                    "status_code": 401,
                    "message": "Haravan Bearer Token không hợp lệ hoặc đã hết hạn.",
                }
            else:
                return {
                    "connected": False,
                    "status_code": res.status_code,
                    "message": f"Haravan API trả về mã lỗi HTTP {res.status_code}: {res.text[:200]}",
                }
        except Exception as ex:
            logger.error(f"Lỗi kết nối Haravan API: {ex}")
            return {
                "connected": False,
                "status_code": 500,
                "message": f"Lỗi ngoại lệ khi gọi Haravan API: {str(ex)}",
            }

    async def _fetch_orders_page_with_retry(
        self,
        client: httpx.AsyncClient,
        params: Dict[str, Any],
        page_label: Any = 1,
    ) -> Optional[List[Dict[str, Any]]]:
        """Execute a single GET /orders.json request with bounded 429 retry handling."""
        url = f"{self.base_url}/orders.json"
        retries = 0
        max_retries = 3

        while True:
            try:
                res = await client.get(url, headers=self.headers, params=params)
            except httpx.RequestError as exc:
                logger.error(f"Lỗi kết nối tới Haravan (trang {page_label}): {exc}")
                return None

            if res.status_code == 200:
                data = res.json()
                return data.get("orders", []) or []
            if res.status_code == 429:
                retries += 1
                if retries > max_retries:
                    logger.error(
                        f"Haravan Rate Limit (429) vượt quá {max_retries} lần thử lại, dừng chu kỳ."
                    )
                    return None
                try:
                    retry_after = min(30, max(1, int(res.headers.get("Retry-After", 2))))
                except (ValueError, TypeError):
                    retry_after = 2
                logger.warning(
                    f"Haravan Rate Limit (429), chờ {retry_after}s (lần thử {retries}/{max_retries})..."
                )
                await asyncio.sleep(retry_after)
                continue
            if res.status_code == 401:
                logger.error("Haravan Bearer Token hết hạn hoặc không có quyền truy cập.")
                return None

            logger.error(f"Lỗi Haravan HTTP {res.status_code}: {res.text[:200]}")
            return None

    async def fetch_latest_orders(
        self,
        limit: int = 100,
        order: str = "updated_at desc",
        created_at_min: Optional[str] = None,
        updated_at_min: Optional[str] = None,
    ) -> List[Dict[str, Any]]:
        """
        Lấy danh sách top N đơn hàng từ Haravan (mặc định sắp theo updated_at desc).
        Tự động phân trang (mỗi trang tối đa 50 đơn theo quy định của Haravan).
        """
        all_orders: List[Dict[str, Any]] = []
        page = 1
        page_size = 50
        max_pages = (limit + page_size - 1) // page_size

        client = self._get_http_client()
        while page <= max_pages and len(all_orders) < limit:
            params: Dict[str, Any] = {
                "limit": page_size,
                "page": page,
                "order": order,
            }
            if created_at_min:
                params["created_at_min"] = created_at_min
            if updated_at_min:
                params["updated_at_min"] = updated_at_min

            orders = await self._fetch_orders_page_with_retry(client, params, page_label=page)
            if not orders:
                break

            all_orders.extend(orders)
            if len(all_orders) >= limit or len(orders) < page_size:
                break
            page += 1
            await asyncio.sleep(0.2)  # Delay nhẹ giữa các trang tránh burst rate limit

        logger.info(
            f"Đã lấy thành công {len(all_orders[:limit])} đơn hàng từ Haravan API (order={order})."
        )
        return all_orders[:limit]

    async def fetch_recent_created_orders(
        self,
        hours: int = 48,
        limit: int = 100,
    ) -> List[Dict[str, Any]]:
        """Lấy các đơn hàng tạo mới gần đây theo created_at desc để không bị sót khi bulk update."""
        created_at_min = (datetime.now(timezone.utc) - timedelta(hours=max(1, hours))).strftime(
            "%Y-%m-%dT%H:%M:%SZ"
        )
        return await self.fetch_latest_orders(
            limit=limit,
            order="created_at desc",
            created_at_min=created_at_min,
        )

    async def fetch_created_orders_since(
        self,
        days: int = 7,
        max_orders: int = 1000,
    ) -> List[Dict[str, Any]]:
        """Kéo toàn bộ đơn hàng được tạo trong N ngày gần nhất từ Haravan."""
        created_at_min = (datetime.now(timezone.utc) - timedelta(days=max(1, days))).strftime(
            "%Y-%m-%dT%H:%M:%SZ"
        )
        return await self.fetch_latest_orders(
            limit=max_orders,
            order="created_at desc",
            created_at_min=created_at_min,
        )

    async def fetch_orders_by_query(
        self,
        query: str,
        limit: int = 20,
    ) -> List[Dict[str, Any]]:
        """Tìm và kéo trực tiếp đơn hàng trên Haravan theo từ khóa / mã đơn."""
        q = str(query or "").strip()
        if not q:
            return []
        client = self._get_http_client()
        params: Dict[str, Any] = {
            "query": q,
            "limit": min(50, max(1, limit)),
        }
        orders = await self._fetch_orders_page_with_retry(client, params, page_label=f"query:{q}")
        return orders or []

    async def _pace_rate_limit(self, headers: Any) -> None:
        """
        Inspect Haravan's `x-haravan-api-call-limit` header (e.g. `12/80`)
        and pause briefly when approaching the leaky-bucket threshold.
        """
        if not headers:
            return
        raw_limit = None
        if hasattr(headers, "get"):
            raw_limit = headers.get("x-haravan-api-call-limit") or headers.get(
                "X-Haravan-Api-Call-Limit"
            )
            if raw_limit is None and hasattr(headers, "items"):
                for key, val in headers.items():
                    if str(key).lower() == "x-haravan-api-call-limit":
                        raw_limit = val
                        break
        if not raw_limit or "/" not in str(raw_limit):
            return
        try:
            used_str, limit_str = str(raw_limit).strip().split("/", 1)
            used = int(used_str.strip())
            limit = int(limit_str.strip())
        except (ValueError, TypeError):
            return
        if limit > 0 and used >= limit - 12:
            logger.debug(
                "Haravan API rate limit approaching (%s/%s), pacing 1.5s",
                used,
                limit,
            )
            await asyncio.sleep(1.5)

    async def _request_json_with_retry(
        self,
        method: str,
        path: str,
        *,
        params: Optional[Dict[str, Any]] = None,
        json_body: Optional[Dict[str, Any]] = None,
        max_retries: int = 3,
        timeout: Optional[float] = None,
    ) -> Dict[str, Any]:
        """
        Execute an authenticated Haravan JSON API call with proactive rate-limit pacing
        and bounded retry on 429, 5xx, and transient network errors.
        Immediately raises `HaravanAPIError` on 401/403/422/other 4xx or exhausted retries.
        """
        url = f"{self.base_url}/{path.lstrip('/')}"
        client = self._get_http_client()
        req_timeout = timeout if timeout is not None else self.timeout
        retries_limit = max(0, int(max_retries))
        attempt = 0

        while True:
            try:
                res = await client.request(
                    method.upper(),
                    url,
                    headers=self.headers,
                    params=params,
                    json=json_body,
                    timeout=req_timeout,
                )
            except httpx.RequestError as exc:
                if attempt < retries_limit:
                    backoff = 2**attempt
                    logger.warning(
                        "Haravan %s %s network error (%s), retry %d/%d in %ss",
                        method.upper(),
                        path,
                        exc,
                        attempt + 1,
                        retries_limit,
                        backoff,
                    )
                    attempt += 1
                    await asyncio.sleep(backoff)
                    continue
                raise HaravanAPIError(
                    status_code=503,
                    message=f"Haravan network error after {retries_limit} retries: {exc}",
                ) from exc

            await self._pace_rate_limit(res.headers)

            if 200 <= res.status_code < 300:
                if not res.content:
                    return {}
                try:
                    data = res.json()
                except ValueError as exc:
                    raise HaravanAPIError(
                        status_code=res.status_code,
                        message=f"Haravan returned invalid JSON for {method.upper()} {path}",
                        response_body=res.text[:500],
                    ) from exc
                return data if isinstance(data, dict) else {"data": data}

            if res.status_code == 429:
                rate_retries = max(retries_limit, 5)
                if attempt < rate_retries:
                    try:
                        retry_after = min(30, max(1, int(res.headers.get("Retry-After", 2))))
                    except (ValueError, TypeError):
                        retry_after = 2
                    wait_sec = min(20, max(retry_after, 2 * (attempt + 1)))
                    logger.warning(
                        "Haravan %s %s rate limited (429), retry %d/%d in %ss",
                        method.upper(),
                        path,
                        attempt + 1,
                        rate_retries,
                        wait_sec,
                    )
                    attempt += 1
                    await asyncio.sleep(wait_sec)
                    continue
                raise HaravanAPIError(
                    status_code=429,
                    message=f"Haravan API rate limit (429) exceeded after {rate_retries} retries",
                    response_body=res.text[:500],
                )

            if res.status_code >= 500:
                if attempt < retries_limit:
                    backoff = 2**attempt
                    logger.warning(
                        "Haravan %s %s returned HTTP %s, retry %d/%d in %ss",
                        method.upper(),
                        path,
                        res.status_code,
                        attempt + 1,
                        retries_limit,
                        backoff,
                    )
                    attempt += 1
                    await asyncio.sleep(backoff)
                    continue
                raise HaravanAPIError(
                    status_code=res.status_code,
                    message=f"Haravan API server error HTTP {res.status_code} after {retries_limit} retries",
                    response_body=res.text[:500],
                )

            raise HaravanAPIError(
                status_code=res.status_code,
                message=f"Haravan API HTTP {res.status_code}: {res.text[:200]}",
                response_body=res.text[:500],
            )

    async def fetch_locations(self) -> List[Dict[str, Any]]:
        """Fetch all Haravan store/warehouse locations (`GET /locations.json`)."""
        data = await self._request_json_with_retry("GET", "/locations.json")
        locations = data.get("locations")
        return locations if isinstance(locations, list) else []

    async def fetch_products_catalog(
        self,
        published_status: str = "published",
        updated_at_min: Optional[str] = None,
        page_size: int = 50,
        max_pages: int = 1000,
    ) -> List[Dict[str, Any]]:
        """
        Fetch Haravan products & variants using `since_id` cursor pagination (`order=id asc`).
        Clamps `page_size` to `1..50` (Haravan API maximum).
        """
        clamped_page_size = min(50, max(1, int(page_size)))
        clamped_max_pages = max(1, int(max_pages))
        all_products: List[Dict[str, Any]] = []
        since_id = 0

        for _ in range(clamped_max_pages):
            params: Dict[str, Any] = {
                "limit": clamped_page_size,
                "order": "id asc",
                "fields": "id,title,published_at,published_scope,updated_at,variants",
            }
            if published_status:
                params["published_status"] = published_status
            if updated_at_min:
                params["updated_at_min"] = updated_at_min
            if since_id > 0:
                params["since_id"] = since_id

            data = await self._request_json_with_retry("GET", "/products.json", params=params)
            batch = data.get("products") or []
            if not isinstance(batch, list) or not batch:
                break

            all_products.extend(batch)

            last_raw_id = batch[-1].get("id") if isinstance(batch[-1], dict) else None
            try:
                last_id = int(last_raw_id) if last_raw_id is not None else 0
            except (ValueError, TypeError):
                last_id = 0

            if len(batch) < clamped_page_size or last_id <= since_id:
                break
            since_id = last_id
            await asyncio.sleep(0.15)

        return all_products

    async def fetch_inventory_locations(
        self,
        location_id: int,
        variant_ids: Sequence[int],
    ) -> Dict[int, Dict[str, Any]]:
        """
        Fetch Haravan inventory levels for a location and a sequence of variant IDs,
        chunked in batches of 50 (`GET /inventory_locations.json`).
        """
        seen = set()
        clean_ids: List[int] = []
        for raw_id in variant_ids:
            try:
                vid = int(raw_id)
            except (ValueError, TypeError):
                continue
            if vid > 0 and vid not in seen:
                seen.add(vid)
                clean_ids.append(vid)

        if not clean_ids:
            return {}

        loc_id_str = str(int(location_id))
        result: Dict[int, Dict[str, Any]] = {}
        chunk_size = 50
        for idx in range(0, len(clean_ids), chunk_size):
            chunk = clean_ids[idx : idx + chunk_size]
            params = {
                "location_ids": loc_id_str,
                "variant_ids": ",".join(str(v) for v in chunk),
            }
            data = await self._request_json_with_retry(
                "GET",
                "/inventory_locations.json",
                params=params,
            )
            rows = data.get("inventory_locations") or []
            if not isinstance(rows, list):
                continue
            for row in rows:
                if not isinstance(row, dict):
                    continue
                raw_vid = row.get("variant_id")
                if raw_vid is None:
                    continue
                try:
                    result[int(raw_vid)] = row
                except (ValueError, TypeError):
                    continue

        return result

    async def set_inventory_quantities(
        self,
        location_id: int,
        line_items: List[Dict[str, int]],
        note: str = "UMP Arito Stock Sync",
        reason: str = "newproduct",
    ) -> Dict[str, Any]:
        """
        Set exact inventory quantities on Haravan for a given location
        (`POST /inventories/adjustorset.json`).
        """
        if not line_items:
            return {"skipped": True, "line_items": 0}

        normalized_items = [
            {
                "product_id": int(item["product_id"]),
                "product_variant_id": int(item["product_variant_id"]),
                "quantity": max(0, int(item["quantity"])),
            }
            for item in line_items
        ]
        payload = {
            "inventory": {
                "location_id": int(location_id),
                "type": "set",
                "reason": reason,
                "note": note,
                "line_items": normalized_items,
            }
        }
        return await self._request_json_with_retry(
            "POST",
            "/inventories/adjustorset.json",
            json_body=payload,
        )

    async def get_variant(self, variant_id: int) -> Dict[str, Any]:
        """Fetch a single Haravan product variant (`GET /variants/{variant_id}.json`)."""
        vid = int(variant_id)
        data = await self._request_json_with_retry("GET", f"/variants/{vid}.json")
        variant = data.get("variant")
        return variant if isinstance(variant, dict) else data

    async def update_variant_price(self, variant_id: int, price: float) -> Dict[str, Any]:
        """Update a single Haravan product variant's retail price (`PUT /variants/{variant_id}.json`)."""
        vid = int(variant_id)
        clean_price = float(round(float(price)))
        if clean_price < 1000.0:
            raise ValueError(f"Refusing to push Haravan price below 1,000 VND: {clean_price}")
        payload = {
            "variant": {
                "id": vid,
                "price": clean_price,
            }
        }
        data = await self._request_json_with_retry(
            "PUT",
            f"/variants/{vid}.json",
            json_body=payload,
        )
        variant = data.get("variant")
        return variant if isinstance(variant, dict) else data

    async def list_webhooks(self) -> List[Dict[str, Any]]:
        """
        Inspect all webhooks registered on the Haravan store (`GET /webhooks.json`).
        Used to audit potential unauthorized third-party listeners or outbound ZNS/SMS/shipping hooks.
        """
        data = await self._request_json_with_retry("GET", "/webhooks.json")
        webhooks = data.get("webhooks") or []
        return webhooks if isinstance(webhooks, list) else []

    async def create_order(self, order_payload: Dict[str, Any]) -> Dict[str, Any]:
        """
        Create an order on Haravan (`POST /orders.json`).
        Returns the created Haravan `order` dictionary.
        """
        data = await self._request_json_with_retry(
            "POST",
            "/orders.json",
            json_body={"order": order_payload},
        )
        order = data.get("order")
        if isinstance(order, dict):
            return order
        return data

    async def cancel_order(
        self,
        order_id: str,
        *,
        reason: str = "other",
        restock: bool = False,
        email: bool = False,
    ) -> Dict[str, Any]:
        """
        Cancel an order on Haravan (`POST /orders/{order_id}/cancel.json`).
        Treats already-cancelled responses idempotently (`already_cancelled=True`).
        """
        clean_id = str(order_id or "").strip()
        if not clean_id:
            raise ValueError("order_id is required to cancel a Haravan order")
        payload = {
            "reason": str(reason or "other"),
            "restock": bool(restock),
            "email": bool(email),
        }
        try:
            return await self._request_json_with_retry(
                "POST",
                f"/orders/{clean_id}/cancel.json",
                json_body=payload,
            )
        except HaravanAPIError as exc:
            body_low = (exc.response_body or exc.message or "").lower()
            if exc.status_code in (404, 422) and (
                "cancel" in body_low
                or "already" in body_low
                or "closed" in body_low
                or "đã hủy" in body_low
                or "đã huỷ" in body_low
            ):
                return {"already_cancelled": True, "order_id": clean_id, "detail": exc.message}
            raise

    # ==========================================================================
    # Read-Only Customer Directory & Vietnam Geo APIs (HARAVAN_TOKEN)
    # ==========================================================================

    async def fetch_customers_count(self) -> int:
        """Fetch total customer count on Haravan (`GET /customers/count.json`)."""
        data = await self._request_json_with_retry("GET", "/customers/count.json")
        try:
            return int(data.get("count") or 0)
        except (TypeError, ValueError):
            return 0

    async def fetch_customers_page(
        self,
        *,
        since_id: Optional[str] = None,
        updated_at_min: Optional[str] = None,
        order: Optional[str] = None,
        limit: int = 50,
        page: Optional[int] = None,
    ) -> List[Dict[str, Any]]:
        """Fetch a page of Haravan customers (`GET /customers.json`) with rate-limit pacing."""
        params: Dict[str, Any] = {"limit": min(50, max(1, int(limit)))}
        if since_id is not None and str(since_id).strip():
            params["since_id"] = str(since_id).strip()
            params["order"] = str(order or "id asc").strip()
        elif order:
            params["order"] = str(order).strip()
        if updated_at_min:
            params["updated_at_min"] = str(updated_at_min).strip()
        if page is not None:
            params["page"] = max(1, int(page))
        data = await self._request_json_with_retry("GET", "/customers.json", params=params)
        customers = data.get("customers") or []
        return customers if isinstance(customers, list) else []

    async def fetch_provinces(self, country_id: int = 241) -> List[Dict[str, Any]]:
        """Fetch official Haravan Vietnam provinces (`GET /countries/241/provinces.json`)."""
        data = await self._request_json_with_retry(
            "GET",
            f"/countries/{int(country_id)}/provinces.json",
            max_retries=1,
            timeout=8.0,
        )
        rows = data.get("provinces") or []
        return rows if isinstance(rows, list) else []

    async def fetch_districts(self, province_id: int) -> List[Dict[str, Any]]:
        """Fetch official Haravan districts for a province (`GET /provinces/{id}/districts.json`)."""
        data = await self._request_json_with_retry(
            "GET",
            f"/provinces/{int(province_id)}/districts.json",
            max_retries=1,
            timeout=8.0,
        )
        rows = data.get("districts") or []
        return rows if isinstance(rows, list) else []

    async def fetch_wards(self, district_id: int) -> List[Dict[str, Any]]:
        """Fetch official Haravan wards for a district (`GET /districts/{id}/wards.json`)."""
        data = await self._request_json_with_retry(
            "GET",
            f"/districts/{int(district_id)}/wards.json",
            max_retries=1,
            timeout=8.0,
        )
        rows = data.get("wards") or []
        return rows if isinstance(rows, list) else []
