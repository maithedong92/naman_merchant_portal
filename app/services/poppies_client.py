"""
HTTP Client for Poppies ERP Master Data & Multi-Channel Pricing Gateway.
Implements strict Fail-Closed semantics (Section 4.3) for Pricing Snapshots.
"""

import asyncio
import logging
import re
from typing import Any, Dict, List, Optional, Tuple
from urllib.parse import quote, urlparse
import httpx

from app.core.config import get_settings
from app.core.exceptions import AppException
from app.services.poppies_channels import (
    POPPIES_STANDARD_CHANNELS,
    consolidate_channel_records,
    get_canonical_channel_meta,
    normalize_channel_code,
)

logger = logging.getLogger("naman_portal.poppies_client")
settings = get_settings()


class PoppiesUpstreamError(AppException):
    """
    Fail-Closed exception raised when Poppies ERP returns HTTP 5xx or network timeout.
    Callers MUST retain Last-Known-Good cache and NEVER clear blocked_skus/exclusions.
    """

    def __init__(
        self,
        message: str,
        status_code: int = 503,
        details: Optional[Dict[str, Any]] = None,
    ):
        payload_details = {
            "channel": "POPPIES_ERP",
            "fail_closed": True,
            "cache_retained": True,
            **(details or {}),
        }
        super().__init__(
            message=message,
            error_code="POPPIES_UPSTREAM_UNAVAILABLE",
            status_code=status_code,
            details=payload_details,
        )


class PoppiesClient:
    """
    HTTP Client connecting to Poppies ERP POS Master Data & Pricing Gateways.
    """

    def __init__(self):
        self.base_url = settings.POPPIES_API_BASE_URL.rstrip("/")
        self.pricing_base_url = getattr(
            settings, "POPPIES_PRICING_BASE_URL", "https://poppies.namanmarket.com/api/v1/pricing"
        ).rstrip("/")
        self.pos_pricing_base_url = getattr(
            settings, "POPPIES_POS_PRICING_BASE_URL", "https://poppies.namanmarket.com/api/v1/pos/pricing"
        ).rstrip("/")
        self.api_key = settings.POPPIES_API_KEY
        self.timeout = settings.POPPIES_TIMEOUT_SECONDS
        self._client: Optional[httpx.AsyncClient] = None
        self._client_loop: Optional[asyncio.AbstractEventLoop] = None

    def _get_client(self) -> httpx.AsyncClient:
        """Return a shared reusable httpx.AsyncClient instance bound to the current event loop."""
        try:
            cur_loop: Optional[asyncio.AbstractEventLoop] = asyncio.get_running_loop()
        except RuntimeError:
            cur_loop = None

        if (
            self._client is None
            or self._client.is_closed
            or (
                cur_loop is not None
                and self._client_loop is not None
                and self._client_loop is not cur_loop
            )
        ):
            self._client = httpx.AsyncClient(timeout=max(self.timeout, 30.0))
            self._client_loop = cur_loop
        return self._client

    async def close(self) -> None:
        """Close the shared httpx.AsyncClient on application shutdown."""
        if self._client is not None and not self._client.is_closed:
            try:
                await self._client.aclose()
            except RuntimeError:
                pass
        self._client = None
        self._client_loop = None

    def _get_headers(self) -> Dict[str, str]:
        return {
            "X-POS-API-Key": self.api_key,
            "Accept": "application/json",
            "User-Agent": "NAM-UMP/PoppiesMasterDataClient",
        }

    @staticmethod
    def _is_localhost_url(url: str) -> bool:
        try:
            host = (urlparse(str(url or "")).hostname or "").lower()
            return host in ("localhost", "127.0.0.1", "::1")
        except Exception:
            return False

    def _allow_local_fallbacks(self, *primary_urls: str) -> bool:
        env = (getattr(settings, "ENVIRONMENT", "") or "").strip().lower()
        if env != "production":
            return True
        return any(self._is_localhost_url(u) for u in primary_urls if u)

    @staticmethod
    def _dedupe_urls(urls: List[str]) -> List[str]:
        seen = set()
        return [u for u in urls if u and not (u in seen or seen.add(u))]

    async def toggle_channel_publish_status(
        self,
        sku: str,
        scope_code: str,
        is_published: bool,
        scope_type: str = "CHANNEL",
    ) -> Dict[str, Any]:
        """
        Call Poppies ERP Pricing API to toggle channel publish status:
        POST /api/v1/pricing/channel-publish-status
        """
        canonical_scope = (
            normalize_channel_code(scope_code)
            if scope_type.upper() == "CHANNEL"
            else scope_code
        )
        payload = {
            "scopeType": scope_type,
            "scopeCode": canonical_scope,
            "sku": sku,
            "isPublished": is_published,
        }
        headers = self._get_headers()
        headers["Content-Type"] = "application/json"

        raw_urls = [f"{self.pricing_base_url}/channel-publish-status"]
        if self._allow_local_fallbacks(self.pricing_base_url):
            raw_urls.extend([
                "http://127.0.0.1:6515/api/v1/pricing/channel-publish-status",
                "http://host.docker.internal:6515/api/v1/pricing/channel-publish-status",
            ])
        raw_urls.append("https://poppies.namanmarket.com/api/v1/pricing/channel-publish-status")
        urls_to_try = self._dedupe_urls(raw_urls)

        last_err = None
        client = self._get_client()
        for url in urls_to_try:
            try:
                resp = await client.post(
                    url,
                    json=payload,
                    headers=headers,
                )
                if resp.status_code in (200, 201):
                    data = resp.json()
                    data["resolved_url"] = url
                    return data
                elif resp.status_code == 404:
                    continue
                else:
                    resp.raise_for_status()
            except Exception as ex:
                last_err = ex

        logger.warning(
            f"Poppies remote pricing API unreachable for SKU {sku} on {canonical_scope}: {last_err}."
        )
        return {
            "success": False,
            "sku": sku,
            "scopeType": scope_type,
            "scopeCode": canonical_scope,
            "isPublished": is_published,
            "message": "Không thể kết nối tới Poppies Pricing API để đồng bộ trạng thái xuất bản.",
            "offline_mode": True,
        }

    async def get_pricing_channels(self) -> Dict[str, Any]:
        """
        Fetch standard 13 Canonical pricing channels from Poppies and apply
        Canonical vs Alias conflict consolidation (Section 2.2).
        """
        raw_urls = [
            f"{self.pos_pricing_base_url}/channels",
            f"{self.pricing_base_url}/channels",
        ]
        if self._allow_local_fallbacks(self.pos_pricing_base_url, self.pricing_base_url):
            raw_urls.extend([
                "http://127.0.0.1:6515/api/v1/pos/pricing/channels",
                "http://host.docker.internal:6515/api/v1/pos/pricing/channels",
            ])
        raw_urls.append("https://poppies.namanmarket.com/api/v1/pos/pricing/channels")
        urls_to_try = self._dedupe_urls(raw_urls)
        headers = self._get_headers()
        client = self._get_client()
        for url in urls_to_try:
            try:
                resp = await client.get(url, headers=headers)
                if resp.status_code == 200:
                    raw_body = resp.json()
                    raw_list = raw_body.get("channels") if isinstance(raw_body, dict) else None
                    if isinstance(raw_list, list):
                        consolidated = consolidate_channel_records(raw_list)
                        return {
                            "success": True,
                            "source": "poppies_live",
                            "resolved_url": url,
                            "total": len(consolidated),
                            "channels": consolidated,
                        }
            except Exception:
                pass

        return {
            "success": True,
            "source": "local_canonical_fallback",
            "total": len(POPPIES_STANDARD_CHANNELS),
            "channels": [dict(c) for c in POPPIES_STANDARD_CHANNELS],
        }

    async def _fetch_price_book_as_snapshot(
        self,
        branch_code: str,
        canonical_channel: str,
        headers: Dict[str, str],
    ) -> Tuple[Optional[Dict[str, Any]], int, Optional[str]]:
        """
        Fetch lightweight `/api/v1/pos/pricing/price-book` (~5 MB vs ~41 MB `/snapshots`)
        and normalize into snapshot schema while preserving Fail-Closed status codes.
        """
        pricebook_urls = [f"{self.pos_pricing_base_url}/price-book"]
        if self._allow_local_fallbacks(self.pos_pricing_base_url):
            pricebook_urls.extend([
                "http://host.docker.internal:6515/api/v1/pos/pricing/price-book",
                "http://127.0.0.1:6515/api/v1/pos/pricing/price-book",
            ])
        pricebook_urls.append("https://poppies.namanmarket.com/api/v1/pos/pricing/price-book")
        unique_pb_urls = self._dedupe_urls(pricebook_urls)
        pb_params: Dict[str, Any] = {
            "branch_code": branch_code,
            "channel_code": canonical_channel,
            "limit": 100000,
        }
        meta = get_canonical_channel_meta(canonical_channel) or {}
        has_pp = bool(meta.get("has_partner_pricing", False))
        pb_status = 503
        pb_err: Optional[str] = None

        client = self._get_client()
        for pb_url in unique_pb_urls:
            try:
                pb_resp = await client.get(
                    pb_url,
                    params=pb_params,
                    headers=headers,
                )
                if pb_resp.status_code == 200:
                    pb_body = pb_resp.json()
                    rows = pb_body.get("price_book") if isinstance(pb_body, dict) else None
                    if isinstance(pb_body, dict) and pb_body.get("success") is not False and isinstance(rows, list):
                        prices_dict: Dict[str, Dict[str, Any]] = {}
                        blocked_list: List[str] = []
                        for row in rows:
                            if not isinstance(row, dict):
                                continue
                            sku_c = str(row.get("sku") or "").strip()
                            if not sku_c:
                                continue
                            allowed = bool(row.get("allowed", True))
                            if not allowed:
                                blocked_list.append(sku_c)
                            p_num = float(row.get("price") or 0.0)
                            prices_dict[sku_c] = {
                                "effective_price": p_num,
                                "base_price": p_num,
                                "allowed_in_context": allowed,
                                "productName": row.get("name"),
                                "barcode": row.get("barcode"),
                                "is_weight_item": bool(row.get("weight_item", False)),
                                "tax_rate_pct": row.get("vat"),
                            }
                        logger.info(
                            f"Đồng bộ thành công {len(prices_dict)} SKU từ Poppies price-book "
                            f"cho kênh {canonical_channel} ({pb_url})"
                        )
                        return (
                            {
                                "success": True,
                                "source": "price_book_fallback",
                                "resolved_url": pb_url,
                                "version": pb_body.get("version"),
                                "branch_code": pb_body.get("branch_code") or branch_code,
                                "channel_code": canonical_channel,
                                "is_active": bool(pb_body.get("is_active", meta.get("is_active", True))),
                                "has_partner_pricing": bool(pb_body.get("has_partner_pricing", has_pp)),
                                "inherited_from": None if has_pp else "STORE",
                                "is_delta": False,
                                "prices": prices_dict,
                                "exclusions": blocked_list,
                            },
                            200,
                            None,
                        )
                elif pb_resp.status_code >= 500:
                    if pb_status != 504:
                        pb_status = pb_resp.status_code
                    pb_err = f"Poppies Price-Book trả về HTTP {pb_resp.status_code} tại {pb_url}"
                    continue
            except httpx.TimeoutException as tex:
                pb_status = 504
                pb_err = f"Timeout kết nối Poppies Price-Book ({tex})"
            except Exception as ex:
                pb_err = str(ex)

        return None, pb_status, pb_err

    async def get_pricing_snapshot(
        self,
        branch_code: str = "10001",
        channel_code: str = "STORE",
        since_version: Optional[str] = None,
        fmt: str = "map",
        prefer_price_book: bool = False,
    ) -> Dict[str, Any]:
        """
        Fetch multi-channel pricing & exclusions snapshot:
        GET /api/v1/pos/pricing/snapshots (Section 4.1 - 4.3).

        STRICT FAIL-CLOSED (U1 Specification):
        Never swallows HTTP 5xx or timeout errors into a fake empty snapshot.
        Raises PoppiesUpstreamError so callers retain Last-Known-Good cache & blocked_skus.
        """
        canonical_channel = normalize_channel_code(channel_code)
        headers = self._get_headers()

        # Resource Optimization: For periodic full background reconciliations without `since_version`,
        # prefer lightweight `/price-book` (~5 MB) before `/snapshots` (~41 MB).
        if prefer_price_book and not since_version:
            pb_snap, _, _ = await self._fetch_price_book_as_snapshot(
                branch_code=branch_code,
                canonical_channel=canonical_channel,
                headers=headers,
            )
            if pb_snap is not None:
                return pb_snap

        params: Dict[str, Any] = {
            "branch_code": branch_code,
            "channel_code": canonical_channel,
            "format": fmt,
        }
        if since_version:
            params["since_version"] = since_version

        urls_to_try: List[str] = self._get_ump_urls("pricing/snapshots") + [
            f"{self.pos_pricing_base_url}/snapshots",
        ]
        if self._allow_local_fallbacks(self.pos_pricing_base_url, self.base_url, self.pricing_base_url):
            urls_to_try.extend([
                "http://host.docker.internal:6515/api/v1/pos/pricing/snapshots",
                "http://127.0.0.1:6515/api/v1/pos/pricing/snapshots",
            ])
        urls_to_try.append("https://poppies.namanmarket.com/api/v1/pos/pricing/snapshots")
        unique_urls = self._dedupe_urls(urls_to_try)

        last_status = 503
        last_err_msg = "Không thể kết nối tới Poppies Pricing Snapshot Gateway."

        client = self._get_client()
        for url in unique_urls:
            try:
                resp = await client.get(
                    url,
                    params=params,
                    headers=headers,
                )
                if resp.status_code == 200:
                    body = resp.json()
                    if not isinstance(body, dict) or body.get("success") is False:
                        raise PoppiesUpstreamError(
                            message="Poppies Pricing Snapshot trả về dữ liệu không hợp lệ.",
                            status_code=502,
                            details={"url": url, "branch_code": branch_code, "channel_code": canonical_channel},
                        )
                    body["resolved_url"] = url
                    return body
                elif resp.status_code == 404:
                    continue
                elif resp.status_code >= 500:
                    last_status = resp.status_code
                    last_err_msg = f"Poppies Snapshot trả về HTTP {resp.status_code} tại {url}"
                    continue
                else:
                    resp.raise_for_status()
            except PoppiesUpstreamError:
                raise
            except httpx.TimeoutException as tex:
                last_status = 504
                last_err_msg = f"Timeout kết nối Poppies Snapshot ({tex})"
            except Exception as ex:
                last_status = 503
                last_err_msg = str(ex)

        # Resilient Fallback: Try Poppies Lightweight Price-Book (`/api/v1/pos/pricing/price-book`)
        # when `/snapshots` returns 404/500 (e.g. ProgrammingError), while still failing closed on 5xx/timeout.
        if not prefer_price_book or since_version:
            pb_snap, pb_status, pb_err = await self._fetch_price_book_as_snapshot(
                branch_code=branch_code,
                canonical_channel=canonical_channel,
                headers=headers,
            )
            if pb_snap is not None:
                return pb_snap
            if pb_status == 504 or (last_status != 504 and pb_status >= 500):
                last_status = pb_status
            if pb_err and last_status == 504:
                last_err_msg = pb_err

        raise PoppiesUpstreamError(
            message=(
                f"Không thể đồng bộ Pricing Snapshot từ Poppies ERP ({last_err_msg}). "
                "Hệ thống giữ nguyên Last-Known-Good Cache và danh sách cấm bán hiện tại (Fail-Closed)."
            ),
            status_code=last_status if last_status >= 500 else 503,
            details={"branch_code": branch_code, "channel_code": canonical_channel},
        )

    def _derive_api_v1_root(self, url: str) -> Optional[str]:
        """Extract `.../api/v1` root from a configured Poppies endpoint URL."""
        if not url:
            return None
        idx = url.find("/api/v1/")
        if idx != -1:
            return url[: idx + len("/api/v1")]
        if url.endswith("/api/v1"):
            return url
        return None

    def _get_ump_urls(self, suffix: str) -> List[str]:
        """Return deduplicated candidate URLs under `/api/v1/ump/{suffix}`."""
        clean_suffix = suffix.lstrip("/")
        roots: List[str] = []
        for candidate_base in (self.pos_pricing_base_url, self.base_url, self.pricing_base_url):
            root = self._derive_api_v1_root(candidate_base)
            if root:
                roots.append(root)
        if self._allow_local_fallbacks(self.pos_pricing_base_url, self.base_url, self.pricing_base_url):
            roots.extend([
                "http://host.docker.internal:6515/api/v1",
                "http://127.0.0.1:6515/api/v1",
            ])
        roots.append("https://poppies.namanmarket.com/api/v1")
        return self._dedupe_urls([f"{r}/ump/{clean_suffix}" for r in roots])

    def _get_master_data_urls(self, suffix: str) -> List[str]:
        """Return deduplicated candidate URLs for Poppies POS Master Data Gateway."""
        clean_suffix = suffix.lstrip("/")
        candidates = [f"{self.base_url}/{clean_suffix}"]
        if self._allow_local_fallbacks(self.base_url):
            candidates.extend([
                f"http://127.0.0.1:6515/api/v1/pos/master-data/{clean_suffix}",
                f"http://host.docker.internal:6515/api/v1/pos/master-data/{clean_suffix}",
            ])
        candidates.append(f"https://poppies.namanmarket.com/api/v1/pos/master-data/{clean_suffix}")
        return self._dedupe_urls(candidates)

    async def get_health(self) -> Dict[str, Any]:
        """Check Poppies ERP UMP/Master Data API health probe (preferring `/api/v1/ump/health`)."""
        urls_to_try = self._get_ump_urls("health") + self._get_master_data_urls("health")
        seen = set()
        unique_urls = [u for u in urls_to_try if not (u in seen or seen.add(u))]
        headers = self._get_headers()

        last_err = None
        client = self._get_client()
        for url in unique_urls:
            try:
                resp = await client.get(url, headers=headers)
                if resp.status_code == 200:
                    return resp.json()
                elif resp.status_code == 404:
                    continue
            except Exception as ex:
                last_err = ex

        if last_err is not None:
            logger.warning(f"Poppies ERP health probe failed: {last_err}")

        return {
            "status": "error",
            "service": "Nam An Poppies POS Master Data Inbound Gateway",
            "error": "Poppies ERP connection failed",
        }

    async def get_sku(self, sku_or_barcode: str, branch_code: Optional[str] = "10001") -> Optional[Dict[str, Any]]:
        """Fetch full Master Data object for 1 SKU / Barcode."""
        if not sku_or_barcode or ".." in sku_or_barcode or not re.fullmatch(r"[A-Za-z0-9._-]+", sku_or_barcode):
            raise ValueError("Invalid sku_or_barcode")
        encoded_sku = quote(sku_or_barcode, safe="")

        params = {}
        if branch_code:
            params["branch_code"] = branch_code

        last_err = None
        client = self._get_client()
        urls_to_try = self._get_ump_urls(f"master-data/sku/{encoded_sku}") + self._get_master_data_urls(
            f"sku/{encoded_sku}"
        )
        seen = set()
        unique_urls = [u for u in urls_to_try if not (u in seen or seen.add(u))]
        for url in unique_urls:
            try:
                resp = await client.get(
                    url,
                    params=params,
                    headers=self._get_headers(),
                )
                if resp.status_code == 200:
                    body = resp.json()
                    return body.get("item")
                elif resp.status_code == 404:
                    continue
            except Exception as ex:
                last_err = ex

        if last_err:
            raise last_err
        return None

    async def get_snapshot(
        self,
        branch_code: str = "10001",
        status_filter: str = "01",
        limit: int = 500,
        offset: int = 0,
    ) -> Dict[str, Any]:
        """Fetch paginated master data SKU snapshot with pricing, TTHH & CTTK stock."""
        params = {
            "branch_code": branch_code,
            "status_filter": status_filter,
            "limit": limit,
            "offset": offset,
        }

        last_err: Optional[Exception] = None
        client = self._get_client()
        urls_to_try = self._get_ump_urls("master-data/snapshot") + self._get_master_data_urls("snapshot")
        seen = set()
        unique_urls = [u for u in urls_to_try if not (u in seen or seen.add(u))]
        for url in unique_urls:
            try:
                resp = await client.get(
                    url,
                    params=params,
                    headers=self._get_headers(),
                )
                if resp.status_code == 404:
                    continue
                resp.raise_for_status()
                return resp.json()
            except Exception as ex:
                last_err = ex

        if last_err:
            raise last_err
        raise PoppiesUpstreamError("Không thể kết nối Poppies Master Data Snapshot.")

    async def get_master_data_snapshot(
        self,
        branch_code: str = "10001",
        status_filter: str = "01",
        limit: int = 500,
        offset: int = 0,
    ) -> Dict[str, Any]:
        """Alias for `get_snapshot` preferring `/api/v1/ump/master-data/snapshot`."""
        return await self.get_snapshot(
            branch_code=branch_code,
            status_filter=status_filter,
            limit=limit,
            offset=offset,
        )

    async def get_conversion_rates(
        self,
        skus: Optional[List[str]] = None,
        search: Optional[str] = None,
        source: Optional[str] = None,
        since: Optional[str] = None,
        limit: int = 500,
        offset: int = 0,
    ) -> Dict[str, Any]:
        """
        Fetch SKU conversion rates from Poppies UMP endpoint:
        GET /api/v1/ump/conversion-rates
        """
        params: Dict[str, Any] = {"limit": limit, "offset": offset}
        if skus:
            cleaned = [str(s).strip() for s in skus if str(s).strip()]
            if cleaned:
                params["skus"] = ",".join(cleaned)
        if search:
            params["search"] = search
        if source:
            params["source"] = source
        if since:
            params["since"] = since

        last_err: Optional[Exception] = None
        client = self._get_client()
        for url in self._get_ump_urls("conversion-rates"):
            try:
                resp = await client.get(url, params=params, headers=self._get_headers())
                if resp.status_code == 200:
                    return resp.json()
                elif resp.status_code == 404:
                    continue
                resp.raise_for_status()
            except Exception as ex:
                last_err = ex

        if last_err:
            raise last_err
        raise PoppiesUpstreamError("Không thể kết nối Poppies UMP Conversion Rates API.")

    async def get_conversion_rate_by_sku(self, sku: str) -> Optional[Dict[str, Any]]:
        """
        Fetch conversion rate metadata for 1 SKU from Poppies UMP endpoint:
        GET /api/v1/ump/conversion-rates/{sku}
        """
        if not sku or ".." in sku or not re.fullmatch(r"[A-Za-z0-9._-]+", sku):
            raise ValueError("Invalid sku")
        encoded_sku = quote(sku, safe="")

        last_err: Optional[Exception] = None
        client = self._get_client()
        for url in self._get_ump_urls(f"conversion-rates/{encoded_sku}"):
            try:
                resp = await client.get(url, headers=self._get_headers())
                if resp.status_code == 200:
                    return resp.json()
                elif resp.status_code == 404:
                    continue
                resp.raise_for_status()
            except Exception as ex:
                last_err = ex

        if last_err:
            raise last_err
        return None

    async def resolve_pricing(
        self,
        skus: List[str],
        branch_code: str = "10001",
        channel_code: str = "STORE",
        **extra: Any,
    ) -> Dict[str, Any]:
        """
        Resolve live pricing & conversion rates via Poppies UMP endpoint:
        POST /api/v1/ump/pricing/resolve
        """
        canonical_channel = normalize_channel_code(channel_code)
        payload: Dict[str, Any] = {
            "skus": [str(s).strip() for s in skus if str(s).strip()],
            "branch_code": branch_code,
            "channel_code": canonical_channel,
            **extra,
        }
        headers = self._get_headers()
        headers["Content-Type"] = "application/json"

        last_err: Optional[Exception] = None
        client = self._get_client()
        for url in self._get_ump_urls("pricing/resolve"):
            try:
                resp = await client.post(url, json=payload, headers=headers)
                if resp.status_code == 200:
                    return resp.json()
                elif resp.status_code == 404:
                    continue
                resp.raise_for_status()
            except Exception as ex:
                last_err = ex

        if last_err:
            raise last_err
        raise PoppiesUpstreamError("Không thể kết nối Poppies UMP Pricing Resolve API.")

    async def get_master_data_changes(
        self,
        since: Optional[str] = None,
        limit: int = 500,
        offset: int = 0,
    ) -> Dict[str, Any]:
        """
        Fetch incremental master data changes (including conversionRate & channelNames updates):
        GET /api/v1/ump/master-data/changes
        """
        params: Dict[str, Any] = {"limit": limit, "offset": offset}
        if since:
            params["since"] = since

        last_err: Optional[Exception] = None
        client = self._get_client()
        for url in self._get_ump_urls("master-data/changes"):
            try:
                resp = await client.get(url, params=params, headers=self._get_headers())
                if resp.status_code == 200:
                    return resp.json()
                elif resp.status_code == 404:
                    continue
                resp.raise_for_status()
            except Exception as ex:
                last_err = ex

        if last_err:
            raise last_err
        raise PoppiesUpstreamError("Không thể kết nối Poppies UMP Master Data Changes API.")

    async def get_channel_names(
        self,
        channel_code: Optional[str] = None,
        skus: Optional[List[str]] = None,
        search: Optional[str] = None,
        since: Optional[str] = None,
        only_custom: bool = True,
        limit: int = 500,
        offset: int = 0,
    ) -> Dict[str, Any]:
        """
        Fetch bilingual (VI/EN) custom product names per channel from Poppies UMP endpoint:
        GET /api/v1/ump/channel-names
        """
        params: Dict[str, Any] = {
            "only_custom": str(bool(only_custom)).lower(),
            "limit": limit,
            "offset": offset,
        }
        if channel_code and str(channel_code).strip().upper() != "ALL":
            params["channel_code"] = str(channel_code).strip().upper()
        if skus:
            cleaned = [str(s).strip() for s in skus if str(s).strip()]
            if cleaned:
                params["skus"] = ",".join(cleaned)
        if search:
            params["search"] = search
        if since:
            params["since"] = since

        last_status = 503
        last_err: Optional[Exception] = None
        client = self._get_client()
        for url in self._get_ump_urls("channel-names"):
            try:
                resp = await client.get(url, params=params, headers=self._get_headers())
                if resp.status_code == 200:
                    return resp.json()
                elif resp.status_code == 404:
                    continue
                if resp.status_code >= 500:
                    last_status = resp.status_code
                resp.raise_for_status()
            except httpx.TimeoutException as tex:
                last_status = 504
                last_err = tex
            except Exception as ex:
                last_err = ex

        raise PoppiesUpstreamError(
            f"Không thể kết nối Poppies UMP Channel Names API ({last_err or 'HTTP error'}).",
            status_code=last_status if last_status >= 500 else 503,
        )

    async def get_channel_names_by_sku(self, sku: str) -> Optional[Dict[str, Any]]:
        """
        Fetch bilingual channel names for 1 SKU from Poppies UMP endpoint:
        GET /api/v1/ump/channel-names/{sku}
        """
        if not sku or ".." in sku or not re.fullmatch(r"[A-Za-z0-9._-]+", sku):
            raise ValueError("Invalid sku")
        encoded_sku = quote(sku, safe="")

        last_err: Optional[Exception] = None
        client = self._get_client()
        for url in self._get_ump_urls(f"channel-names/{encoded_sku}"):
            try:
                resp = await client.get(url, headers=self._get_headers())
                if resp.status_code == 200:
                    return resp.json()
                elif resp.status_code == 404:
                    continue
                resp.raise_for_status()
            except Exception as ex:
                last_err = ex

        if last_err:
            raise last_err
        return None

    async def get_cttk_records(
        self,
        store_code: Optional[str] = None,
        only_positive: bool = True,
        limit: int = 5000,
        offset: int = 0,
    ) -> Dict[str, Any]:
        """Fetch instant stock inventory records across warehouses & stores."""
        params: Dict[str, Any] = {
            "only_positive": str(only_positive).lower(),
            "limit": limit,
            "offset": offset,
        }
        if store_code:
            params["store_code"] = store_code

        last_err: Optional[Exception] = None
        client = self._get_client()
        for url in self._get_master_data_urls("cttk-records"):
            try:
                resp = await client.get(
                    url,
                    params=params,
                    headers=self._get_headers(),
                )
                resp.raise_for_status()
                return resp.json()
            except Exception as ex:
                last_err = ex

        if last_err:
            raise last_err
        raise PoppiesUpstreamError("Không thể kết nối Poppies CTTK Records.")

    @staticmethod
    def _validate_promotion_code(promotion_code: str) -> str:
        code = str(promotion_code or "").strip()
        if not code or ".." in code or not re.fullmatch(r"[A-Za-z0-9._-]+", code):
            raise ValueError("Invalid promotion_code")
        return code

    async def get_promotions(
        self,
        *,
        channel_code: Optional[str] = None,
        branch_code: Optional[str] = None,
        status: str = "active",
        updated_since: Optional[str] = None,
        limit: int = 100,
        offset: int = 0,
    ) -> Dict[str, Any]:
        """
        Fetch promotions list from Poppies UMP endpoint:
        GET /api/v1/ump/promotions
        """
        params: Dict[str, Any] = {
            "status": str(status or "active").strip(),
            "limit": max(1, min(500, int(limit))),
            "offset": max(0, int(offset)),
        }
        if channel_code and str(channel_code).strip().upper() != "ALL":
            params["channel_code"] = str(channel_code).strip().upper()
        if branch_code and str(branch_code).strip().upper() != "ALL":
            params["branch_code"] = str(branch_code).strip()
        if updated_since:
            params["updated_since"] = str(updated_since).strip()

        last_status = 503
        last_err: Optional[Exception] = None
        client = self._get_client()
        for url in self._get_ump_urls("promotions"):
            try:
                resp = await client.get(url, params=params, headers=self._get_headers())
                if resp.status_code == 200:
                    return resp.json()
                elif resp.status_code == 404:
                    continue
                if resp.status_code >= 500:
                    last_status = resp.status_code
                resp.raise_for_status()
            except httpx.TimeoutException as tex:
                last_status = 504
                last_err = tex
            except Exception as ex:
                last_err = ex

        raise PoppiesUpstreamError(
            f"Không thể kết nối Poppies UMP Promotions API ({last_err or 'HTTP error'}).",
            status_code=last_status if last_status >= 500 else 503,
        )

    async def get_promotion_detail(
        self,
        promotion_code: str,
        channel_code: Optional[str] = None,
    ) -> Optional[Dict[str, Any]]:
        """
        Fetch single promotion detail from Poppies UMP endpoint:
        GET /api/v1/ump/promotions/{promotion_code}
        Returns None on HTTP 404.
        """
        code = self._validate_promotion_code(promotion_code)
        encoded_code = quote(code, safe="")
        params: Dict[str, Any] = {}
        if channel_code and str(channel_code).strip().upper() != "ALL":
            params["channel_code"] = str(channel_code).strip().upper()

        last_status = 503
        last_err: Optional[Exception] = None
        saw_404 = False
        client = self._get_client()
        for url in self._get_ump_urls(f"promotions/{encoded_code}"):
            try:
                resp = await client.get(url, params=params or None, headers=self._get_headers())
                if resp.status_code == 200:
                    return resp.json()
                elif resp.status_code == 404:
                    saw_404 = True
                    last_err = None
                    continue
                if resp.status_code >= 500:
                    last_status = resp.status_code
                resp.raise_for_status()
            except httpx.TimeoutException as tex:
                last_status = 504
                last_err = tex
            except Exception as ex:
                last_err = ex

        if saw_404 and last_err is None:
            return None
        raise PoppiesUpstreamError(
            f"Không thể lấy chi tiết CTKM {code} từ Poppies ({last_err or 'HTTP error'}).",
            status_code=last_status if last_status >= 500 else 503,
        )

    async def report_promotion_sync_status(
        self,
        promotion_code: str,
        *,
        channel_code: str,
        branch_code: str,
        sync_status: str,
        channel_campaign_id: Optional[str] = None,
        error_message: Optional[str] = None,
        synced_at: Optional[str] = None,
    ) -> Dict[str, Any]:
        """
        Report channel promotion sync result back to Poppies ERP:
        POST /api/v1/ump/promotions/{promotion_code}/sync-status
        Never raises fatal errors so upstream callback hiccups do not revert local sync state.
        """
        code = self._validate_promotion_code(promotion_code)
        encoded_code = quote(code, safe="")
        payload: Dict[str, Any] = {
            "channel_code": str(channel_code or "").strip().upper(),
            "branch_code": str(branch_code or "").strip(),
            "sync_status": str(sync_status or "").strip().upper(),
        }
        if channel_campaign_id is not None:
            payload["channel_campaign_id"] = str(channel_campaign_id)
        if error_message is not None:
            payload["error_message"] = str(error_message)[:1000]
        if synced_at is not None:
            payload["synced_at"] = str(synced_at)

        headers = self._get_headers()
        headers["Content-Type"] = "application/json"

        last_err: Optional[Exception] = None
        client = self._get_client()
        for url in self._get_ump_urls(f"promotions/{encoded_code}/sync-status"):
            try:
                resp = await client.post(url, json=payload, headers=headers)
                if resp.status_code in (200, 201):
                    data = resp.json() if resp.content else {}
                    if isinstance(data, dict):
                        data.setdefault("success", True)
                        return data
                    return {"success": True, "response": data}
                elif resp.status_code == 404:
                    continue
                resp.raise_for_status()
            except Exception as ex:
                last_err = ex

        logger.warning(
            f"Poppies promotion sync-status callback failed for {code} "
            f"({payload['channel_code']}/{payload['branch_code']}): {last_err}"
        )
        return {"success": False, "error": str(last_err or "Callback failed")}

    # ------------------------------------------------------------------
    # Poppies -> NAM_UMP Scoped User & Password Hash Sync API (INQ-20261216-0042)
    # ------------------------------------------------------------------
    def _get_user_sync_api_key(self) -> str:
        cfg = get_settings()
        return str(getattr(cfg, "UMP_USER_SYNC_API_KEY", "") or "").strip()

    @property
    def is_user_sync_configured(self) -> bool:
        key = self._get_user_sync_api_key()
        return bool(key and len(key) >= 16 and not key.startswith("your_"))

    def _get_user_sync_headers(self) -> Dict[str, str]:
        key = self._get_user_sync_api_key()
        if not key:
            raise PoppiesUpstreamError(
                "Thiếu cấu hình UMP_USER_SYNC_API_KEY (X-UMP-User-Sync-Key) để đồng bộ tài khoản từ Poppies.",
                status_code=503,
            )
        return {
            "X-UMP-User-Sync-Key": key,
            "Accept": "application/json",
            "User-Agent": "NAM-UMP/PoppiesUserSyncClient",
        }

    async def get_ump_users(
        self,
        *,
        status: str = "all",
        updated_since: Optional[str] = None,
        search: Optional[str] = None,
        include_unusable_passwords: bool = True,
        limit: int = 200,
        offset: int = 0,
    ) -> Dict[str, Any]:
        """Fetch paginated users + bcrypt hashes from Poppies `GET /api/v1/ump/users`."""
        headers = self._get_user_sync_headers()
        params: Dict[str, Any] = {
            "status": str(status or "all").strip().lower(),
            "include_unusable_passwords": "true" if include_unusable_passwords else "false",
            "limit": max(1, min(500, int(limit))),
            "offset": max(0, int(offset)),
        }
        if updated_since:
            params["updated_since"] = str(updated_since).strip()
        if search and search.strip():
            params["search"] = search.strip()

        client = self._get_client()
        last_err: Optional[Exception] = None
        last_status: int = 503
        for url in self._get_ump_urls("users"):
            try:
                resp = await client.get(url, params=params, headers=headers)
                if resp.status_code == 200:
                    data = resp.json()
                    if isinstance(data, dict):
                        return data
                    return {"items": data if isinstance(data, list) else []}
                if resp.status_code == 404:
                    continue
                last_status = resp.status_code
                if resp.status_code in (401, 403):
                    raise PoppiesUpstreamError(
                        f"Poppies từ chối X-UMP-User-Sync-Key (HTTP {resp.status_code}). Kiểm tra UMP_USER_SYNC_API_KEY.",
                        status_code=resp.status_code,
                    )
                resp.raise_for_status()
            except PoppiesUpstreamError:
                raise
            except httpx.TimeoutException as tex:
                last_status = 504
                last_err = tex
            except Exception as ex:
                last_err = ex

        raise PoppiesUpstreamError(
            f"Không thể kéo danh sách user từ Poppies /api/v1/ump/users ({last_err or 'HTTP error'}).",
            status_code=last_status if last_status >= 500 else 503,
        )

    async def get_ump_user_by_identifier(self, identifier: str) -> Optional[Dict[str, Any]]:
        """Fetch a single user from Poppies `GET /api/v1/ump/users/{identifier}`."""
        clean_id = str(identifier or "").strip()
        if not clean_id:
            return None
        headers = self._get_user_sync_headers()
        encoded = quote(clean_id, safe="")
        client = self._get_client()
        last_err: Optional[Exception] = None
        last_status: int = 503
        saw_404 = False
        for url in self._get_ump_urls(f"users/{encoded}"):
            try:
                resp = await client.get(url, headers=headers)
                if resp.status_code == 200:
                    data = resp.json()
                    if isinstance(data, dict):
                        return data.get("user") if isinstance(data.get("user"), dict) else data
                    return None
                if resp.status_code == 404:
                    saw_404 = True
                    continue
                last_status = resp.status_code
                if resp.status_code in (401, 403):
                    raise PoppiesUpstreamError(
                        f"Poppies từ chối X-UMP-User-Sync-Key (HTTP {resp.status_code}).",
                        status_code=resp.status_code,
                    )
                resp.raise_for_status()
            except PoppiesUpstreamError:
                raise
            except httpx.TimeoutException as tex:
                last_status = 504
                last_err = tex
            except Exception as ex:
                last_err = ex

        if saw_404 and last_err is None:
            return None
        raise PoppiesUpstreamError(
            f"Không thể kéo thông tin user '{clean_id}' từ Poppies ({last_err or 'HTTP error'}).",
            status_code=last_status if last_status >= 500 else 503,
        )

    def _is_trusted_poppies_pull_url(self, raw_url: str) -> bool:
        """
        Strict SSRF guard for webhook-supplied `kit_pull_url_ump`:
        only allows Poppies trusted hosts (matching configured base URLs / poppies.namanmarket.com)
        and paths strictly under `/api/v1/ump/kits`.
        """
        if not raw_url or not isinstance(raw_url, str):
            return False
        candidate = raw_url.strip()
        if any(ch in candidate for ch in ("\r", "\n", "\t", " ", "\\")):
            return False
        try:
            parsed = urlparse(candidate)
        except Exception:
            return False
        if parsed.username or parsed.password:
            return False
        scheme = (parsed.scheme or "").lower()
        host = (parsed.hostname or "").lower()
        path = parsed.path or ""
        if scheme not in ("https", "http") or not host:
            return False
        if not path.startswith("/api/v1/ump/kits") or ".." in path:
            return False

        allowed_hosts = {"poppies.namanmarket.com"}
        allowed_http_hosts: set[str] = set()
        for base in (self.base_url, self.pricing_base_url, self.pos_pricing_base_url):
            try:
                bp = urlparse(str(base or ""))
                bh = (bp.hostname or "").lower()
                if bh:
                    allowed_hosts.add(bh)
                    if (bp.scheme or "").lower() == "http":
                        allowed_http_hosts.add(bh)
            except Exception:
                continue
        if self._allow_local_fallbacks(self.pos_pricing_base_url, self.base_url, self.pricing_base_url):
            local_hosts = {"127.0.0.1", "localhost", "host.docker.internal"}
            allowed_hosts.update(local_hosts)
            allowed_http_hosts.update(local_hosts)

        if host not in allowed_hosts:
            return False
        if scheme == "http" and host not in allowed_http_hosts:
            return False
        return True

    def _resolve_kit_pull_urls(self, kit_id: str, pull_url: Optional[str] = None) -> List[str]:
        """Build deduplicated trusted candidate URLs for `GET /api/v1/ump/kits/{kit_id}`."""
        encoded_id = quote(kit_id, safe="")
        default_urls = self._get_ump_urls(f"kits/{encoded_id}")
        if not pull_url or not isinstance(pull_url, str):
            return default_urls

        clean_pull = pull_url.strip()
        extra_urls: List[str] = []
        if clean_pull.startswith("/api/v1/ump/kits/") and not clean_pull.startswith("//") and ".." not in clean_pull:
            for base_u in default_urls:
                parsed_b = urlparse(base_u)
                if parsed_b.scheme and parsed_b.netloc:
                    extra_urls.append(f"{parsed_b.scheme}://{parsed_b.netloc}{clean_pull}")
        elif self._is_trusted_poppies_pull_url(clean_pull):
            extra_urls.append(clean_pull)
        else:
            logger.warning(
                f"Từ chối kit_pull_url_ump không nằm trong whitelist Poppies (SSRF guard): {clean_pull[:120]}"
            )

        return self._dedupe_urls(extra_urls + default_urls)

    async def get_kits(
        self,
        category: str = "POPPIES",
        since: Optional[str] = None,
        include_inactive: bool = False,
        limit: int = 100,
        offset: int = 0,
    ) -> Dict[str, Any]:
        """
        Pull Poppies ERP V2 Kit/SO catalog from `GET /api/v1/ump/kits`.
        Defaults to `category="POPPIES"` (`281`–`284` Poppies V2 kits).
        Strictly Fail-Closed: raises `PoppiesUpstreamError` on 5xx/timeout.
        """
        norm_category = str(category or "POPPIES").strip().upper() or "POPPIES"
        params: Dict[str, Any] = {
            "category": norm_category,
            "include_inactive": "true" if include_inactive else "false",
            "limit": max(1, min(500, int(limit or 100))),
            "offset": max(0, int(offset or 0)),
        }
        if since and str(since).strip():
            params["since"] = str(since).strip()

        client = self._get_client()
        last_err: Optional[Exception] = None
        last_status: int = 503
        for url in self._get_ump_urls("kits"):
            try:
                resp = await client.get(url, params=params, headers=self._get_headers())
                if resp.status_code == 200:
                    data = resp.json()
                    if isinstance(data, dict):
                        return data
                    return {"success": True, "items": data if isinstance(data, list) else []}
                if resp.status_code == 404:
                    continue
                last_status = resp.status_code
                if resp.status_code in (401, 403):
                    raise PoppiesUpstreamError(
                        f"Poppies từ chối xác thực khi kéo Kit/SO (HTTP {resp.status_code}).",
                        status_code=resp.status_code,
                    )
                resp.raise_for_status()
            except PoppiesUpstreamError:
                raise
            except httpx.TimeoutException as tex:
                last_status = 504
                last_err = tex
            except Exception as ex:
                last_err = ex

        raise PoppiesUpstreamError(
            f"Không thể kéo danh sách Kit/SO từ Poppies /api/v1/ump/kits ({last_err or 'HTTP error'}).",
            status_code=last_status if last_status >= 500 else 503,
            details={"category": norm_category},
        )

    async def get_kit_by_id(
        self,
        kit_id: str,
        pull_url: Optional[str] = None,
    ) -> Optional[Dict[str, Any]]:
        """
        Pull 1 Kit/SO detail from `GET /api/v1/ump/kits/{kit_id}` (with SSRF-validated optional `pull_url`).
        Returns `None` on HTTP 404, raises `PoppiesUpstreamError` on 5xx/timeout (Fail-Closed).
        """
        clean_id = str(kit_id or "").strip()
        if not clean_id or ".." in clean_id or not re.fullmatch(r"[A-Za-z0-9._-]+", clean_id):
            raise ValueError("Invalid kit_id")

        client = self._get_client()
        last_err: Optional[Exception] = None
        last_status: int = 503
        saw_404 = False
        for url in self._resolve_kit_pull_urls(clean_id, pull_url=pull_url):
            try:
                resp = await client.get(url, headers=self._get_headers())
                if resp.status_code == 200:
                    data = resp.json()
                    return data if isinstance(data, dict) else None
                if resp.status_code == 404:
                    saw_404 = True
                    continue
                last_status = resp.status_code
                if resp.status_code in (401, 403):
                    raise PoppiesUpstreamError(
                        f"Poppies từ chối xác thực khi kéo Kit '{clean_id}' (HTTP {resp.status_code}).",
                        status_code=resp.status_code,
                    )
                resp.raise_for_status()
            except PoppiesUpstreamError:
                raise
            except httpx.TimeoutException as tex:
                last_status = 504
                last_err = tex
            except Exception as ex:
                last_err = ex

        if saw_404 and last_err is None:
            return None
        raise PoppiesUpstreamError(
            f"Không thể kéo chi tiết Kit '{clean_id}' từ Poppies ({last_err or 'HTTP error'}).",
            status_code=last_status if last_status >= 500 else 503,
            details={"kit_id": clean_id},
        )


poppies_client = PoppiesClient()
