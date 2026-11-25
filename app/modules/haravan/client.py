import asyncio
from datetime import datetime, timedelta, timezone
import logging
from typing import Any, Dict, List, Optional
import httpx

from app.core.config import get_settings

logger = logging.getLogger("naman_portal.haravan.client")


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
