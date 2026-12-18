from __future__ import annotations

from datetime import datetime, timedelta, timezone
from pathlib import Path
import re
import sys
from types import SimpleNamespace
from typing import Any, Dict, List, Optional, Tuple
from unittest.mock import AsyncMock, MagicMock, patch

import httpx
from httpx import ASGITransport, AsyncClient
from jinja2 import Environment, FileSystemLoader
import pytest
import pytest_asyncio
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker, create_async_engine

from app.api.deps import get_current_user
from app.core.database import Base, get_db
from app.core.security import hash_password
from app.main import app
from app.models.channel import Channel
from app.models.haravan_inventory import (
    HaravanInventorySyncSetting,
    HaravanVariantMapping,
)
from app.models.inventory import StoreInventory
from app.models.operational_error import ErrorSeverity, OperationalErrorLog
from app.models.product import ChannelProductMapping, Product
from app.models.store import Store
from app.models.sync_log import SyncLog
from app.models.user import User, UserRole
from app.modules.haravan.client import HaravanAPIError, HaravanClient
from app.modules.haravan.inventory_sync_service import (
    DEFAULT_SOURCE_STORE_CODES,
    HARAVAN_INVENTORY_SYNC_TYPE,
    HaravanInventorySyncService,
    haravan_inventory_sync_service,
)
from app.modules.haravan.inventory_worker import (
    HaravanInventorySyncWorker,
    haravan_inventory_sync_worker,
)
from app.services.arito_sql_client import AritoSQLClient, AritoSQLError
from app.services.daily_audit_service import DailyAnomalyAuditService
from app.services.error_service import error_service

ROOT_DIR = Path(__file__).resolve().parent.parent
TEMPLATES_DIR = ROOT_DIR / "app" / "templates"
STATIC_DIR = ROOT_DIR / "app" / "static"


# ==============================================================================
# Fixtures & Helpers
# ==============================================================================


@pytest_asyncio.fixture
async def inv_db_factory():
    """Isolated in-memory SQLite async engine + session factory for Haravan inventory sync tests."""
    engine = create_async_engine("sqlite+aiosqlite:///:memory:", echo=False)
    async with engine.begin() as conn:
        await conn.run_sync(Base.metadata.create_all)

    factory = async_sessionmaker(engine, class_=AsyncSession, expire_on_commit=False)
    yield factory
    await engine.dispose()


def _make_user(
    *,
    uid: str,
    username: str,
    role: UserRole,
    is_superuser: bool = False,
    store_id: Optional[str] = None,
) -> User:
    return User(
        id=uid,
        username=username,
        email=f"{username}@namanmarket.com.vn",
        full_name=username,
        hashed_password=hash_password("StrongPass123!"),
        role=role.value,
        is_active=True,
        is_superuser=is_superuser,
        store_id=store_id,
    )


async def _seed_stores_and_web_channel(db: AsyncSession) -> Tuple[Dict[str, Store], Channel]:
    stores: Dict[str, Store] = {}
    for code in DEFAULT_SOURCE_STORE_CODES:
        st = Store(
            id=f"store-{code}",
            code=code,
            name=f"Nam An Branch {code}",
            is_active=True,
        )
        db.add(st)
        stores[code] = st

    web_ch = Channel(
        id="ch-web",
        code="WEB",
        name="Website Nam An",
        is_active=True,
    )
    db.add(web_ch)
    await db.commit()
    return stores, web_ch


def _mock_httpx_response(
    status_code: int,
    json_data: Any = None,
    *,
    headers: Optional[Dict[str, str]] = None,
    text_body: Optional[str] = None,
) -> httpx.Response:
    req = httpx.Request("GET", "https://apis.haravan.com/com/test")
    if json_data is not None:
        return httpx.Response(status_code=status_code, json=json_data, headers=headers, request=req)
    return httpx.Response(
        status_code=status_code,
        text=text_body or "",
        headers=headers,
        request=req,
    )


# ==============================================================================
# 1. AritoSQLClient Unit Tests
# ==============================================================================


class TestAritoSQLClient:
    def test_normalize_host_strips_instance_when_port_positive(self):
        assert AritoSQLClient._normalize_host("db.naman.local\\NAMAN2025", 55492) == "db.naman.local"
        assert AritoSQLClient._normalize_host("  10.0.0.5\\SQLEXPRESS  ", 1433) == "10.0.0.5"
        assert AritoSQLClient._normalize_host("db.naman.local\\NAMAN2025", 0) == "db.naman.local\\NAMAN2025"
        assert AritoSQLClient._normalize_host("10.0.0.5", 55492) == "10.0.0.5"

    @pytest.mark.asyncio
    async def test_fail_closed_when_disabled_or_unconfigured(self):
        disabled_client = AritoSQLClient(
            enabled=False,
            host="sql.naman.vn\\NAMAN2025",
            port=55492,
            database="NAMAN2025",
            user="readonly_user",
            password="SecretPassword!99",
        )
        assert disabled_client.is_configured() is False
        with pytest.raises(AritoSQLError):
            await disabled_client.fetch_stock_by_branches(["10001"], skus=["290001230000"])

        status = await disabled_client.check_connection()
        assert status["connected"] is False
        assert status["enabled"] is False
        assert status["configured"] is False

        missing_pw_client = AritoSQLClient(
            enabled=True,
            host="sql.naman.vn",
            port=55492,
            database="NAMAN2025",
            user="readonly_user",
            password="",
        )
        assert missing_pw_client.is_configured() is False
        with pytest.raises(AritoSQLError):
            await missing_pw_client.fetch_stock_by_branches(["10001"])

    @pytest.mark.asyncio
    async def test_password_redacted_in_error_and_health_check(self):
        raw_secret = "UltraSecretAritoPwd!2026"
        client = AritoSQLClient(
            enabled=True,
            host="sql.naman.vn\\NAMAN2025",
            port=55492,
            database="NAMAN2025",
            user="arito_ro",
            password=raw_secret,
        )

        fake_pytds = MagicMock()
        fake_pytds.connect.side_effect = RuntimeError(
            f"Login failed for user 'arito_ro' using password='{raw_secret}'"
        )

        with patch.dict(sys.modules, {"pytds": fake_pytds}):
            with pytest.raises(AritoSQLError) as exc_info:
                await client.fetch_stock_by_branches(["10001"], skus=["SKU001"])
            assert raw_secret not in str(exc_info.value)
            assert "***" in str(exc_info.value)

            # Verify normalized host without \NAMAN2025 was passed to pytds.connect
            connect_kwargs = fake_pytds.connect.call_args.kwargs
            assert connect_kwargs["dsn"] == "sql.naman.vn"
            assert connect_kwargs["port"] == 55492

            health = await client.check_connection()
            assert health["connected"] is False
            assert raw_secret not in health["message"]
            assert "***" in health["message"]

    @pytest.mark.asyncio
    async def test_cttk_sql_query_structure_and_chunking_over_1000_skus(self):
        client = AritoSQLClient(
            enabled=True,
            host="sql.naman.vn\\NAMAN2025",
            port=55492,
            database="NAMAN2025",
            user="arito_ro",
            password="SafeTestPassword",
        )

        executed_calls: List[Tuple[str, Tuple[Any, ...]]] = []

        class FakeCursor:
            def __init__(self) -> None:
                self._call_idx = 0

            def execute(self, sql: str, params: Tuple[Any, ...]) -> None:
                executed_calls.append((sql, params))
                self._call_idx += 1

            def fetchall(self):
                if self._call_idx == 1:
                    return [("  SKU-0000  ", " 10001 ", 12.5), ("SKU-0001", "10004", -3.0)]
                if self._call_idx == 2:
                    return [("SKU-1000", "10005", 7.0)]
                return [("SKU-2049", "10008", 4.25)]

            def close(self) -> None:
                pass

        class FakeConn:
            def cursor(self) -> FakeCursor:
                return FakeCursor()

            def close(self) -> None:
                pass

        fake_pytds = MagicMock()
        fake_pytds.connect.return_value = FakeConn()

        skus = [f"SKU-{i:04d}" for i in range(2050)]
        branches = ["10001", "10004", "10005", "10006", "10008"]

        with patch.dict(sys.modules, {"pytds": fake_pytds}):
            stock_map = await client.fetch_stock_by_branches(branches, skus=skus)

        # 2050 SKUs -> 3 chunks: 1000 + 1000 + 50
        assert len(executed_calls) == 3
        assert len(executed_calls[0][1]) == len(branches) + 1000
        assert len(executed_calls[1][1]) == len(branches) + 1000
        assert len(executed_calls[2][1]) == len(branches) + 50

        for sql, _ in executed_calls:
            assert "FROM dbo.cttk WITH (NOLOCK)" in sql
            # Poppies SSOT (INQ-20261218-0043): MUST include blank ma_lo (LOCHUNG offset rows)
            assert "ma_lo" not in sql
            # Exclude Position B damaged/pending-exchange stock without raw '%' LIKE pitfalls in pytds
            assert "RIGHT(UPPER(LTRIM(RTRIM(ISNULL(ma_vi_tri, '')))), 1) <> 'B'" in sql
            assert "LIKE '%" not in sql
            assert "LTRIM(RTRIM(ma_kho)) IN (" in sql
            assert "GROUP BY LTRIM(RTRIM(ma_vt)), LTRIM(RTRIM(ma_kho))" in sql

        assert stock_map[("SKU-0000", "10001")] == pytest.approx(12.5)
        assert stock_map[("SKU-0001", "10004")] == pytest.approx(0.0)  # clamped >= 0
        assert stock_map[("SKU-1000", "10005")] == pytest.approx(7.0)
        assert stock_map[("SKU-2049", "10008")] == pytest.approx(4.25)


# ==============================================================================
# 2. HaravanClient Unit Tests
# ==============================================================================


class TestHaravanClientInventoryAPIs:
    @pytest.mark.asyncio
    async def test_fetch_products_catalog_order_id_asc_and_since_id_zero_overlap(self):
        client = HaravanClient(base_url="https://apis.haravan.com/com", token="test-tok")
        seen_params: List[Dict[str, Any]] = []

        page1 = [{"id": 100 + i, "title": f"P{i}", "variants": []} for i in range(1, 51)]
        page2 = [{"id": 150 + i, "title": f"P{50 + i}", "variants": []} for i in range(1, 13)]

        async def fake_request(method, url, headers=None, params=None, json=None, timeout=None):
            seen_params.append(dict(params or {}))
            if len(seen_params) == 1:
                return _mock_httpx_response(200, {"products": page1}, headers={"x-haravan-api-call-limit": "10/80"})
            return _mock_httpx_response(200, {"products": page2}, headers={"x-haravan-api-call-limit": "11/80"})

        mock_http = AsyncMock()
        mock_http.is_closed = False
        mock_http.request = AsyncMock(side_effect=fake_request)
        client._http_client = mock_http

        products = await client.fetch_products_catalog(published_status="published", page_size=50)
        assert len(products) == 62
        ids = [p["id"] for p in products]
        assert len(ids) == len(set(ids))  # zero overlap
        assert seen_params[0]["order"] == "id asc"
        assert "since_id" not in seen_params[0]
        assert seen_params[1]["order"] == "id asc"
        assert seen_params[1]["since_id"] == 150

    @pytest.mark.asyncio
    async def test_rate_limit_header_pacing_and_429_retry(self):
        client = HaravanClient(base_url="https://apis.haravan.com/com", token="test-tok")
        sleep_calls: List[float] = []

        async def fake_sleep(seconds: float):
            sleep_calls.append(seconds)

        responses = [
            _mock_httpx_response(
                429,
                text_body="Too Many Requests",
                headers={"Retry-After": "3", "x-haravan-api-call-limit": "80/80"},
            ),
            _mock_httpx_response(
                200,
                {"locations": [{"id": 476571, "name": "Nam An Market"}]},
                headers={"x-haravan-api-call-limit": "70/80"},
            ),
        ]
        mock_http = AsyncMock()
        mock_http.is_closed = False
        mock_http.request = AsyncMock(side_effect=responses)
        client._http_client = mock_http

        with patch("app.modules.haravan.client.asyncio.sleep", side_effect=fake_sleep):
            locations = await client.fetch_locations()

        assert len(locations) == 1
        assert locations[0]["id"] == 476571
        # Pacing 1.5s from 80/80, retry 3s from Retry-After, pacing 1.5s from 70/80
        assert 1.5 in sleep_calls
        assert 3 in sleep_calls

    @pytest.mark.asyncio
    @pytest.mark.parametrize("status_code", [401, 403, 422])
    async def test_401_403_422_raise_haravan_api_error_without_retry(self, status_code: int):
        client = HaravanClient(base_url="https://apis.haravan.com/com", token="test-tok")
        mock_http = AsyncMock()
        mock_http.is_closed = False
        mock_http.request = AsyncMock(
            return_value=_mock_httpx_response(status_code, text_body=f"err-{status_code}")
        )
        client._http_client = mock_http

        with pytest.raises(HaravanAPIError) as exc_info:
            await client.set_inventory_quantities(
                location_id=476571,
                line_items=[{"product_id": 1, "product_variant_id": 2, "quantity": 5}],
            )
        assert exc_info.value.status_code == status_code
        assert f"err-{status_code}" in exc_info.value.response_body
        assert mock_http.request.await_count == 1  # no retry on 4xx

    @pytest.mark.asyncio
    async def test_fetch_inventory_locations_chunks_by_50(self):
        client = HaravanClient(base_url="https://apis.haravan.com/com", token="test-tok")
        captured_chunks: List[List[str]] = []

        async def fake_request(method, url, headers=None, params=None, json=None, timeout=None):
            vids = str((params or {}).get("variant_ids") or "").split(",")
            captured_chunks.append(vids)
            rows = [{"variant_id": int(v), "qty_available": int(v) % 10} for v in vids if v]
            return _mock_httpx_response(200, {"inventory_locations": rows})

        mock_http = AsyncMock()
        mock_http.is_closed = False
        mock_http.request = AsyncMock(side_effect=fake_request)
        client._http_client = mock_http

        variant_ids = list(range(1001, 1126)) + [1001, -5, 0]  # 125 valid unique IDs
        levels = await client.fetch_inventory_locations(476571, variant_ids)

        assert [len(c) for c in captured_chunks] == [50, 50, 25]
        assert len(levels) == 125
        assert levels[1001]["qty_available"] == 1

    @pytest.mark.asyncio
    async def test_set_inventory_quantities_exact_payload(self):
        client = HaravanClient(base_url="https://apis.haravan.com/com", token="test-tok")
        captured_call: Dict[str, Any] = {}

        async def fake_request(method, url, headers=None, params=None, json=None, timeout=None):
            captured_call["method"] = method
            captured_call["url"] = url
            captured_call["json"] = json
            return _mock_httpx_response(201, {"inventory": {"id": 999}})

        mock_http = AsyncMock()
        mock_http.is_closed = False
        mock_http.request = AsyncMock(side_effect=fake_request)
        client._http_client = mock_http

        await client.set_inventory_quantities(
            location_id=476571,
            line_items=[
                {"product_id": 1001, "product_variant_id": 2001, "quantity": 15},
                {"product_id": 1002, "product_variant_id": 2002, "quantity": -4},
            ],
            note="Canary test",
            reason="newproduct",
        )

        assert captured_call["method"] == "POST"
        assert captured_call["url"] == "https://apis.haravan.com/com/inventories/adjustorset.json"
        assert captured_call["json"] == {
            "inventory": {
                "location_id": 476571,
                "type": "set",
                "reason": "newproduct",
                "note": "Canary test",
                "line_items": [
                    {"product_id": 1001, "product_variant_id": 2001, "quantity": 15},
                    {"product_id": 1002, "product_variant_id": 2002, "quantity": 0},
                ],
            }
        }


# ==============================================================================
# 3. HaravanInventorySyncService Core Logic & Edge Cases
# ==============================================================================


class TestHaravanInventorySyncService:
    @pytest.mark.asyncio
    async def test_bilingual_mapping_upsert_and_identical_target_fanout(self, inv_db_factory):
        hv_client = MagicMock(spec=HaravanClient)
        arito_client = MagicMock(spec=AritoSQLClient)

        hv_client.fetch_products_catalog = AsyncMock(
            return_value=[
                {
                    "id": 10001,
                    "title": "Cá hồi Na Uy 500g (VI)",
                    "published_scope": "web",
                    "updated_at": "2026-12-07T02:00:00Z",
                    "variants": [
                        {
                            "id": 20001,
                            "sku": "290001230000",
                            "title": "Default Title",
                            "inventory_management": "haravan",
                            "inventory_policy": "deny",
                        }
                    ],
                },
                {
                    "id": 10002,
                    "title": "Norwegian Salmon 500g (EN)",
                    "published_scope": "web",
                    "updated_at": "2026-12-07T02:00:00Z",
                    "variants": [
                        {
                            "id": 20002,
                            "sku": "290001230000",
                            "title": "Default Title",
                            "inventory_management": "haravan",
                            "inventory_policy": "deny",
                        }
                    ],
                },
                {
                    "id": 10003,
                    "title": "Unmapped SKU Product",
                    "published_scope": "web",
                    "variants": [
                        {"id": 20003, "sku": "NO_SUCH_SKU", "inventory_management": "haravan"},
                        {"id": 20004, "sku": "", "inventory_management": "haravan"},
                        {"id": 20005, "sku": "290001230000", "inventory_management": None},
                    ],
                },
            ]
        )
        hv_client.set_inventory_quantities = AsyncMock(return_value={"ok": True})
        arito_client.fetch_stock_by_branches = AsyncMock(
            return_value={
                ("290001230000", "10001"): 10.0,
                ("290001230000", "10004"): 5.0,
            }
        )

        service = HaravanInventorySyncService(client=hv_client, arito_client=arito_client)

        async with inv_db_factory() as db:
            await _seed_stores_and_web_channel(db)
            db.add(
                Product(
                    id="prod-salmon",
                    sku="290001230000",
                    name="Cá hồi Na Uy 500g",
                    base_price=320000.0,
                    conversion_rate=1.0,
                    is_active=True,
                )
            )
            await db.commit()

            cat_res = await service.sync_catalog_mappings(db, full_sync=True)
            assert cat_res["success"] is True
            assert cat_res["products_scanned"] == 3
            assert cat_res["variants_upserted"] == 5
            assert cat_res["variants_eligible"] == 2
            assert cat_res["variants_ineligible"] == 3
            assert cat_res["bilingual_skus"] == 1

            # Verify ineligible reasons persisted
            m20003 = (
                await db.execute(
                    select(HaravanVariantMapping).where(
                        HaravanVariantMapping.haravan_variant_id == 20003
                    )
                )
            ).scalar_one()
            m20004 = (
                await db.execute(
                    select(HaravanVariantMapping).where(
                        HaravanVariantMapping.haravan_variant_id == 20004
                    )
                )
            ).scalar_one()
            m20005 = (
                await db.execute(
                    select(HaravanVariantMapping).where(
                        HaravanVariantMapping.haravan_variant_id == 20005
                    )
                )
            ).scalar_one()
            assert m20003.ineligible_reason == "sku_not_in_ump"
            assert m20004.ineligible_reason == "missing_sku"
            assert m20005.ineligible_reason == "inventory_management:none"

            # Live sync should fan out identical target_qty=15 to both VI (20001) and EN (20002)
            sync_res = await service.sync_inventory(db, dry_run=False, triggered_by="qa")
            assert sync_res["success"] is True
            assert sync_res["pushed_variants"] == 2
            sent_items = hv_client.set_inventory_quantities.call_args.kwargs["line_items"]
            assert sent_items == [
                {"product_id": 10001, "product_variant_id": 20001, "quantity": 15},
                {"product_id": 10002, "product_variant_id": 20002, "quantity": 15},
            ]

    @pytest.mark.asyncio
    async def test_exact_sellable_stock_math_across_5_stores_with_conversion_rates_and_clamping(
        self, inv_db_factory
    ):
        hv_client = MagicMock(spec=HaravanClient)
        arito_client = MagicMock(spec=AritoSQLClient)

        # Direct Arito stock across 5 stores:
        # SKU-HALF (rate=0.5):
        #   10001: arito=1.3, reserved=0.2, safety=0.0 -> avail=1.1 -> floor(1.1/0.5)=2
        #   10004: arito=0.4, reserved=0.0, safety=0.0 -> avail=0.4 -> floor(0.4/0.5)=0
        #   10005: arito=2.0, reserved=3.0, safety=1.0 -> avail=0.0 (clamped) -> 0
        #   10006: arito=1.5, reserved=0.0, safety=0.5 -> avail=1.0 -> floor(1.0/0.5)=2
        #   10008: arito=0.5, reserved=0.0, safety=0.0 -> avail=0.5 -> floor(0.5/0.5)=1
        #   Total = 2 + 0 + 0 + 2 + 1 = 5
        #
        # SKU-QUARTER (rate=0.25):
        #   10001: arito=0.80, reserved=0.05, safety=0.0 -> avail=0.75 -> floor(0.75/0.25)=3
        #   10004: arito=0.60, reserved=0.0,  safety=0.0 -> avail=0.60 -> floor(0.60/0.25)=2
        #   10005: arito=0.20, reserved=0.50, safety=0.0 -> avail=0.00 -> 0
        #   10006: arito=0.00, reserved=0.0,  safety=0.0 -> avail=0.00 -> 0
        #   10008: arito=0.25, reserved=0.0,  safety=0.0 -> avail=0.25 -> floor(0.25/0.25)=1
        #   Total = 3 + 2 + 0 + 0 + 1 = 6
        arito_client.fetch_stock_by_branches = AsyncMock(
            return_value={
                ("SKU-HALF", "10001"): 1.3,
                ("SKU-HALF", "10004"): 0.4,
                ("SKU-HALF", "10005"): 2.0,
                ("SKU-HALF", "10006"): 1.5,
                ("SKU-HALF", "10008"): 0.5,
                ("SKU-QUARTER", "10001"): 0.80,
                ("SKU-QUARTER", "10004"): 0.60,
                ("SKU-QUARTER", "10005"): 0.20,
                ("SKU-QUARTER", "10006"): 0.00,
                ("SKU-QUARTER", "10008"): 0.25,
            }
        )
        hv_client.fetch_inventory_locations = AsyncMock(return_value={})

        service = HaravanInventorySyncService(client=hv_client, arito_client=arito_client)

        async with inv_db_factory() as db:
            stores, _ = await _seed_stores_and_web_channel(db)
            p_half = Product(
                id="p-half",
                sku="SKU-HALF",
                name="Thịt bò 500g",
                base_price=200000.0,
                conversion_rate=0.5,
                is_active=True,
            )
            p_quarter = Product(
                id="p-quarter",
                sku="SKU-QUARTER",
                name="Phô mai 250g",
                base_price=180000.0,
                conversion_rate=0.25,
                is_active=True,
            )
            db.add_all([p_half, p_quarter])
            db.add_all(
                [
                    StoreInventory(
                        store_id=stores["10001"].id,
                        product_id=p_half.id,
                        sku="SKU-HALF",
                        total_stock=999.0,  # ignored because ARITO_DIRECT uses Arito SQL total
                        reserved_stock=0.2,
                        safety_stock=0.0,
                    ),
                    StoreInventory(
                        store_id=stores["10005"].id,
                        product_id=p_half.id,
                        sku="SKU-HALF",
                        total_stock=2.0,
                        reserved_stock=3.0,
                        safety_stock=1.0,
                    ),
                    StoreInventory(
                        store_id=stores["10006"].id,
                        product_id=p_half.id,
                        sku="SKU-HALF",
                        total_stock=1.5,
                        reserved_stock=0.0,
                        safety_stock=0.5,
                    ),
                    StoreInventory(
                        store_id=stores["10001"].id,
                        product_id=p_quarter.id,
                        sku="SKU-QUARTER",
                        total_stock=0.8,
                        reserved_stock=0.05,
                        safety_stock=0.0,
                    ),
                    StoreInventory(
                        store_id=stores["10005"].id,
                        product_id=p_quarter.id,
                        sku="SKU-QUARTER",
                        total_stock=0.2,
                        reserved_stock=0.5,
                        safety_stock=0.0,
                    ),
                    HaravanVariantMapping(
                        haravan_variant_id=30001,
                        haravan_product_id=3000,
                        sku="SKU-HALF",
                        product_id=p_half.id,
                        is_published=True,
                        sync_eligible=True,
                    ),
                    HaravanVariantMapping(
                        haravan_variant_id=30002,
                        haravan_product_id=3001,
                        sku="SKU-QUARTER",
                        product_id=p_quarter.id,
                        is_published=True,
                        sync_eligible=True,
                    ),
                ]
            )
            await db.commit()

            preview = await service.preview_inventory(db, fetch_live_haravan=False)
            assert preview["success"] is True
            by_sku = {item["sku"]: item for item in preview["items"]}

            assert by_sku["SKU-HALF"]["target_qty"] == 5
            assert by_sku["SKU-HALF"]["branches"]["10001"]["packs"] == 2
            assert by_sku["SKU-HALF"]["branches"]["10004"]["packs"] == 0
            assert by_sku["SKU-HALF"]["branches"]["10005"]["available"] == 0.0
            assert by_sku["SKU-HALF"]["branches"]["10005"]["packs"] == 0
            assert by_sku["SKU-HALF"]["branches"]["10006"]["packs"] == 2
            assert by_sku["SKU-HALF"]["branches"]["10008"]["packs"] == 1

            assert by_sku["SKU-QUARTER"]["target_qty"] == 6
            assert by_sku["SKU-QUARTER"]["branches"]["10001"]["packs"] == 3
            assert by_sku["SKU-QUARTER"]["branches"]["10004"]["packs"] == 2
            assert by_sku["SKU-QUARTER"]["branches"]["10005"]["packs"] == 0
            assert by_sku["SKU-QUARTER"]["branches"]["10008"]["packs"] == 1

    @pytest.mark.asyncio
    async def test_governance_inactive_product_and_web_channel_disabled_force_zero(
        self, inv_db_factory
    ):
        hv_client = MagicMock(spec=HaravanClient)
        arito_client = MagicMock(spec=AritoSQLClient)
        arito_client.fetch_stock_by_branches = AsyncMock(
            return_value={
                ("SKU-INACTIVE", "10001"): 50.0,
                ("SKU-WEB-OFF", "10001"): 40.0,
                ("SKU-OK", "10001"): 12.0,
            }
        )
        service = HaravanInventorySyncService(client=hv_client, arito_client=arito_client)

        async with inv_db_factory() as db:
            _, web_ch = await _seed_stores_and_web_channel(db)
            p_inactive = Product(
                id="p-inact", sku="SKU-INACTIVE", name="Ngưng bán", base_price=10000.0, is_active=False
            )
            p_web_off = Product(
                id="p-weboff", sku="SKU-WEB-OFF", name="Tắt kênh Web", base_price=10000.0, is_active=True
            )
            p_ok = Product(
                id="p-ok", sku="SKU-OK", name="Bán bình thường", base_price=10000.0, is_active=True
            )
            db.add_all([p_inactive, p_web_off, p_ok])
            db.add(
                ChannelProductMapping(
                    product_id=p_web_off.id,
                    channel_id=web_ch.id,
                    is_enabled=False,
                )
            )
            db.add(
                ChannelProductMapping(
                    product_id=p_ok.id,
                    channel_id=web_ch.id,
                    is_enabled=True,
                )
            )
            db.add_all(
                [
                    HaravanVariantMapping(
                        haravan_variant_id=40001,
                        haravan_product_id=4001,
                        sku="SKU-INACTIVE",
                        product_id=p_inactive.id,
                        is_published=True,
                        sync_eligible=True,
                    ),
                    HaravanVariantMapping(
                        haravan_variant_id=40002,
                        haravan_product_id=4002,
                        sku="SKU-WEB-OFF",
                        product_id=p_web_off.id,
                        is_published=True,
                        sync_eligible=True,
                    ),
                    HaravanVariantMapping(
                        haravan_variant_id=40003,
                        haravan_product_id=4003,
                        sku="SKU-OK",
                        product_id=p_ok.id,
                        is_published=True,
                        sync_eligible=True,
                    ),
                ]
            )
            await db.commit()

            preview = await service.preview_inventory(db, fetch_live_haravan=False)
            assert preview["success"] is True
            by_sku = {i["sku"]: i for i in preview["items"]}
            assert by_sku["SKU-INACTIVE"]["target_qty"] == 0
            assert by_sku["SKU-INACTIVE"]["reason"] == "product_inactive_or_missing"
            assert by_sku["SKU-WEB-OFF"]["target_qty"] == 0
            assert by_sku["SKU-WEB-OFF"]["reason"] == "web_channel_disabled"
            assert by_sku["SKU-OK"]["target_qty"] == 12
            assert by_sku["SKU-OK"]["reason"] == "ok"

    @pytest.mark.asyncio
    async def test_fail_closed_on_arito_sql_error_zero_writes_and_logs_error(self, inv_db_factory):
        hv_client = MagicMock(spec=HaravanClient)
        hv_client.set_inventory_quantities = AsyncMock()
        arito_client = MagicMock(spec=AritoSQLClient)
        arito_client.fetch_stock_by_branches = AsyncMock(
            side_effect=AritoSQLError("VPN timeout to Arito SQL 10.0.0.1:55492")
        )

        service = HaravanInventorySyncService(client=hv_client, arito_client=arito_client)

        async with inv_db_factory() as db:
            await _seed_stores_and_web_channel(db)
            prod = Product(id="p-fc", sku="SKU-FC", name="Test FC", base_price=50000.0, is_active=True)
            db.add(prod)
            db.add(
                HaravanVariantMapping(
                    haravan_variant_id=50001,
                    haravan_product_id=5001,
                    sku="SKU-FC",
                    product_id=prod.id,
                    is_published=True,
                    sync_eligible=True,
                )
            )
            await db.commit()

            res = await service.sync_inventory(db, dry_run=False, triggered_by="qa")
            assert res["success"] is False
            assert "VPN timeout" in res["error"]
            assert res["pushed_variants"] == 0
            hv_client.set_inventory_quantities.assert_not_awaited()

            # OperationalErrorLog recorded
            err_logs = (
                await db.execute(
                    select(OperationalErrorLog).where(
                        OperationalErrorLog.error_code == "HARAVAN_ARITO_SQL_ERROR"
                    )
                )
            ).scalars().all()
            assert len(err_logs) == 1
            assert err_logs[0].module == "HARAVAN"
            assert err_logs[0].severity == ErrorSeverity.ERROR.value

            # SyncLog FAILED recorded
            sync_logs = (
                await db.execute(
                    select(SyncLog).where(SyncLog.sync_type == HARAVAN_INVENTORY_SYNC_TYPE)
                )
            ).scalars().all()
            assert len(sync_logs) == 1
            assert sync_logs[0].status == "FAILED"

    @pytest.mark.asyncio
    async def test_default_dry_run_and_canary_push_while_auto_sync_disabled(self, inv_db_factory):
        hv_client = MagicMock(spec=HaravanClient)
        hv_client.set_inventory_quantities = AsyncMock(return_value={"ok": True})
        arito_client = MagicMock(spec=AritoSQLClient)
        arito_client.fetch_stock_by_branches = AsyncMock(
            return_value={
                ("290001230000", "10001"): 9.0,
                ("290009999999", "10001"): 30.0,
            }
        )
        service = HaravanInventorySyncService(client=hv_client, arito_client=arito_client)

        async with inv_db_factory() as db:
            await _seed_stores_and_web_channel(db)
            p1 = Product(id="p-c1", sku="290001230000", name="Canary SKU", base_price=100000.0, is_active=True)
            p2 = Product(id="p-c2", sku="290009999999", name="Other SKU", base_price=100000.0, is_active=True)
            db.add_all([p1, p2])
            db.add_all(
                [
                    HaravanVariantMapping(
                        haravan_variant_id=60001,
                        haravan_product_id=6001,
                        sku="290001230000",
                        product_id=p1.id,
                        is_published=True,
                        sync_eligible=True,
                    ),
                    HaravanVariantMapping(
                        haravan_variant_id=60002,
                        haravan_product_id=6002,
                        sku="290001230000",
                        product_id=p1.id,
                        is_published=True,
                        sync_eligible=True,
                    ),
                    HaravanVariantMapping(
                        haravan_variant_id=60003,
                        haravan_product_id=6003,
                        sku="290009999999",
                        product_id=p2.id,
                        is_published=True,
                        sync_eligible=True,
                    ),
                ]
            )
            await db.commit()

            # 1. Default dry_run=None when auto_sync_enabled=False -> DRY_RUN, zero write calls
            dry_res = await service.sync_inventory(db, dry_run=None, triggered_by="WORKER")
            assert dry_res["success"] is True
            assert dry_res["dry_run"] is True
            assert dry_res["changed_variants"] == 3
            assert dry_res["pushed_variants"] == 0
            hv_client.set_inventory_quantities.assert_not_awaited()

            last_log = (
                await db.execute(
                    select(SyncLog).where(SyncLog.sync_type == HARAVAN_INVENTORY_SYNC_TYPE)
                )
            ).scalar_one()
            assert last_log.status == "DRY_RUN"

            # 2. Canary push for single SKU while auto_sync_enabled is still False
            canary_res = await service.sync_inventory(
                db,
                skus=["290001230000"],
                dry_run=False,
                triggered_by="admin",
                reason="canary",
            )
            assert canary_res["success"] is True
            assert canary_res["dry_run"] is False
            assert canary_res["total_skus"] == 1
            assert canary_res["pushed_variants"] == 2
            hv_client.set_inventory_quantities.assert_awaited_once()
            sent = hv_client.set_inventory_quantities.call_args.kwargs["line_items"]
            assert [i["product_variant_id"] for i in sent] == [60001, 60002]
            assert all(i["quantity"] == 9 for i in sent)

    @pytest.mark.asyncio
    async def test_422_binary_split_isolates_only_offending_variant(self, inv_db_factory):
        hv_client = MagicMock(spec=HaravanClient)
        bad_variant_id = 70002

        async def fake_set_qty(location_id, line_items, note="", reason="newproduct"):
            if any(item["product_variant_id"] == bad_variant_id for item in line_items):
                raise HaravanAPIError(
                    422,
                    "Unprocessable Entity",
                    response_body='{"errors":"variant does not track inventory"}',
                )
            return {"ok": True}

        hv_client.set_inventory_quantities = AsyncMock(side_effect=fake_set_qty)
        arito_client = MagicMock(spec=AritoSQLClient)
        arito_client.fetch_stock_by_branches = AsyncMock(
            return_value={
                ("SKU-B1", "10001"): 4.0,
                ("SKU-B2", "10001"): 5.0,
                ("SKU-B3", "10001"): 6.0,
            }
        )

        service = HaravanInventorySyncService(client=hv_client, arito_client=arito_client)

        async with inv_db_factory() as db:
            await _seed_stores_and_web_channel(db)
            for idx, (sku, vid, pid) in enumerate(
                [("SKU-B1", 70001, 7001), ("SKU-B2", 70002, 7002), ("SKU-B3", 70003, 7003)],
                start=1,
            ):
                p = Product(id=f"p-b{idx}", sku=sku, name=f"Prod {sku}", base_price=50000.0, is_active=True)
                db.add(p)
                db.add(
                    HaravanVariantMapping(
                        haravan_variant_id=vid,
                        haravan_product_id=pid,
                        sku=sku,
                        product_id=p.id,
                        is_published=True,
                        sync_eligible=True,
                    )
                )
            await db.commit()

            res = await service.sync_inventory(db, dry_run=False, triggered_by="qa")
            assert res["success"] is True
            assert res["pushed_variants"] == 2
            assert res["skipped_ineligible"] == 1
            assert res["failed_variants"] == 0

            rows = (
                await db.execute(
                    select(HaravanVariantMapping).order_by(HaravanVariantMapping.haravan_variant_id.asc())
                )
            ).scalars().all()
            by_vid = {r.haravan_variant_id: r for r in rows}

            assert by_vid[70001].sync_eligible is True
            assert by_vid[70001].last_sync_status == "SUCCESS"
            assert by_vid[70001].last_pushed_qty == 4

            assert by_vid[70002].sync_eligible is False
            assert (by_vid[70002].ineligible_reason or "").startswith("haravan_422:")
            assert by_vid[70002].last_sync_status == "SKIPPED"

            assert by_vid[70003].sync_eligible is True
            assert by_vid[70003].last_sync_status == "SUCCESS"
            assert by_vid[70003].last_pushed_qty == 6

    @pytest.mark.asyncio
    @pytest.mark.parametrize("auth_code", [401, 403])
    async def test_401_403_immediate_stop_and_critical_error_log(self, inv_db_factory, auth_code: int):
        hv_client = MagicMock(spec=HaravanClient)
        hv_client.set_inventory_quantities = AsyncMock(
            side_effect=HaravanAPIError(auth_code, f"Auth failed HTTP {auth_code}")
        )
        arito_client = MagicMock(spec=AritoSQLClient)
        arito_client.fetch_stock_by_branches = AsyncMock(
            return_value={
                ("SKU-A1", "10001"): 3.0,
                ("SKU-A2", "10001"): 7.0,
            }
        )
        service = HaravanInventorySyncService(client=hv_client, arito_client=arito_client)

        async with inv_db_factory() as db:
            await _seed_stores_and_web_channel(db)
            # Force batch_size=1 so there would be 2 batches if not stopped immediately
            setting = await service.get_or_create_settings(db)
            setting.batch_size = 1
            for idx, (sku, vid, pid) in enumerate([("SKU-A1", 80001, 8001), ("SKU-A2", 80002, 8002)], start=1):
                p = Product(id=f"p-a{idx}", sku=sku, name=sku, base_price=10000.0, is_active=True)
                db.add(p)
                db.add(
                    HaravanVariantMapping(
                        haravan_variant_id=vid,
                        haravan_product_id=pid,
                        sku=sku,
                        product_id=p.id,
                        is_published=True,
                        sync_eligible=True,
                    )
                )
            await db.commit()

            res = await service.sync_inventory(db, dry_run=False, triggered_by="qa")
            assert res["success"] is False
            assert res["auth_stopped"] is True
            assert res["batches_sent"] == 1
            assert hv_client.set_inventory_quantities.await_count == 1  # halted immediately before batch 2

            crit_logs = (
                await db.execute(
                    select(OperationalErrorLog).where(
                        OperationalErrorLog.error_code == "HARAVAN_INVENTORY_AUTH_ERROR"
                    )
                )
            ).scalars().all()
            assert len(crit_logs) == 1
            assert crit_logs[0].severity == ErrorSeverity.CRITICAL.value
            assert crit_logs[0].http_status_code == auth_code


# ==============================================================================
# 4. HaravanInventorySyncWorker Tests (SQLite + PG Advisory Lock + Telemetry)
# ==============================================================================


class TestHaravanInventorySyncWorker:
    @pytest.mark.asyncio
    async def test_worker_sync_once_sqlite_full_then_delta_and_error_recovery(self, inv_db_factory):
        worker = HaravanInventorySyncWorker(session_factory=inv_db_factory)

        with patch.object(
            haravan_inventory_sync_service,
            "sync_catalog_mappings",
            new=AsyncMock(return_value={"success": True, "products_scanned": 2}),
        ) as mock_cat, patch.object(
            haravan_inventory_sync_service,
            "sync_inventory",
            new=AsyncMock(
                side_effect=[
                    {"success": False, "error": "Arito SQL connection lost"},
                    {"success": True, "dry_run": True, "pushed_variants": 0},
                    {"success": True, "dry_run": True, "pushed_variants": 0},
                ]
            ),
        ), patch.object(
            error_service,
            "report_worker_failure",
            new=AsyncMock(),
        ) as mock_fail, patch.object(
            error_service,
            "report_worker_recovery",
            new=AsyncMock(),
        ) as mock_recover:
            # Cycle 1: fails -> consecutive_failures=1 + report_worker_failure
            r1 = await worker.sync_once()
            assert r1["success"] is False
            assert worker.consecutive_failures == 1
            assert "Arito SQL connection lost" in (worker.last_error or "")
            mock_fail.assert_awaited_once()
            mock_recover.assert_not_awaited()

            # Cycle 2: succeeds (full reconcile because last_full_reconcile_at is still None) -> recovers!
            r2 = await worker.sync_once()
            assert r2["success"] is True
            assert r2["is_full_reconcile"] is True
            assert worker.consecutive_failures == 0
            assert worker.last_error is None
            mock_recover.assert_awaited_once()

            # Update last_catalog_sync_at so cycle 3 runs as delta
            async with inv_db_factory() as db:
                st = await haravan_inventory_sync_service.get_or_create_settings(db)
                st.last_catalog_sync_at = datetime.now(timezone.utc)
                await db.commit()

            # Cycle 3: delta sync
            r3 = await worker.sync_once()
            assert r3["success"] is True
            assert r3["is_full_reconcile"] is False
            assert mock_cat.await_args_list[-1].kwargs["full_sync"] is False

            status = worker.get_status()
            assert status["consecutive_failures"] == 0
            assert status["last_sync_time"] is not None

    @pytest.mark.asyncio
    async def test_worker_pg_advisory_lock_skips_when_locked_by_another_worker(self):
        fake_lock_res = MagicMock()
        fake_lock_res.scalar.return_value = False

        fake_lock_conn = AsyncMock()
        fake_lock_conn.execute = AsyncMock(return_value=fake_lock_res)

        fake_raw_conn = AsyncMock()
        fake_raw_conn.execution_options = AsyncMock(return_value=fake_lock_conn)

        class FakeConnectCtx:
            async def __aenter__(self):
                return fake_raw_conn

            async def __aexit__(self, exc_type, exc, tb):
                return False

        fake_bind = MagicMock()
        fake_bind.dialect.name = "postgresql"
        fake_bind.connect.return_value = FakeConnectCtx()

        fake_db = MagicMock()
        fake_db.bind = fake_bind

        class FakeSessionCtx:
            async def __aenter__(self):
                return fake_db

            async def __aexit__(self, exc_type, exc, tb):
                return False

        worker = HaravanInventorySyncWorker(session_factory=lambda: FakeSessionCtx())
        res = await worker.sync_once()
        assert res["success"] is True
        assert res["skipped"] is True
        assert res["reason"] == "another_worker_running"


# ==============================================================================
# 5. API RBAC & Integration Tests (All 6 /api/v1/haravan/inventory/* Endpoints)
# ==============================================================================


class TestHaravanInventoryAPIAndRBAC:
    @pytest.mark.asyncio
    async def test_rbac_matrix_staff_cs_super_admin(self, inv_db_factory):
        staff_user = _make_user(
            uid="u-staff", username="branch_staff", role=UserRole.STAFF, store_id="store-10001"
        )
        cs_user = _make_user(uid="u-cs", username="cs_dispatcher", role=UserRole.CS)
        admin_user = _make_user(
            uid="u-admin", username="super_admin", role=UserRole.SUPER_ADMIN, is_superuser=True
        )

        # Seed a product & variant mapping
        async with inv_db_factory() as db:
            await _seed_stores_and_web_channel(db)
            prod = Product(
                id="p-api-1",
                sku="290001230000",
                name="Bơ hữu cơ 500g",
                base_price=85000.0,
                conversion_rate=1.0,
                is_active=True,
            )
            db.add(prod)
            db.add(
                HaravanVariantMapping(
                    haravan_variant_id=90001,
                    haravan_product_id=9001,
                    sku="290001230000",
                    product_id=prod.id,
                    product_title="Bơ hữu cơ 500g",
                    variant_title="Default Title",
                    inventory_management="haravan",
                    is_published=True,
                    sync_eligible=True,
                )
            )
            await db.commit()

        async def override_db():
            async with inv_db_factory() as session:
                yield session

        active_user: Dict[str, User] = {"current": staff_user}
        app.dependency_overrides[get_db] = override_db
        app.dependency_overrides[get_current_user] = lambda: active_user["current"]

        try:
            with patch.object(
                haravan_inventory_sync_service.arito_client,
                "check_connection",
                new=AsyncMock(
                    return_value={
                        "connected": True,
                        "enabled": True,
                        "configured": True,
                        "host": "sql.naman.local",
                        "port": 55492,
                        "database": "NAMAN2025",
                        "cttk_rows": 42000,
                        "message": "OK",
                    }
                ),
            ), patch.object(
                haravan_inventory_sync_service.arito_client,
                "fetch_stock_by_branches",
                new=AsyncMock(return_value={("290001230000", "10001"): 14.0}),
            ), patch.object(
                haravan_inventory_sync_service.client,
                "fetch_inventory_locations",
                new=AsyncMock(return_value={90001: {"variant_id": 90001, "qty_available": 10}}),
            ), patch.object(
                haravan_inventory_sync_service.client,
                "fetch_products_catalog",
                new=AsyncMock(
                    return_value=[
                        {
                            "id": 9001,
                            "title": "Bơ hữu cơ 500g",
                            "published_scope": "web",
                            "variants": [
                                {
                                    "id": 90001,
                                    "sku": "290001230000",
                                    "title": "Default Title",
                                    "inventory_management": "haravan",
                                }
                            ],
                        }
                    ]
                ),
            ), patch.object(
                haravan_inventory_sync_service.client,
                "set_inventory_quantities",
                new=AsyncMock(return_value={"ok": True}),
            ) as mock_push:
                async with AsyncClient(
                    transport=ASGITransport(app=app), base_url="http://test"
                ) as ac:
                    # ---- STAFF: denied 403 on write AND read endpoints ----
                    active_user["current"] = staff_user
                    assert (await ac.get("/api/v1/haravan/inventory/status")).status_code == 403
                    assert (
                        await ac.patch(
                            "/api/v1/haravan/inventory/settings", json={"auto_sync_enabled": True}
                        )
                    ).status_code == 403
                    assert (await ac.post("/api/v1/haravan/inventory/catalog/sync")).status_code == 403
                    assert (await ac.post("/api/v1/haravan/inventory/preview", json={})).status_code == 403
                    assert (
                        await ac.post("/api/v1/haravan/inventory/sync", json={"dry_run": True})
                    ).status_code == 403
                    assert (await ac.get("/api/v1/haravan/inventory/mappings")).status_code == 403

                    # ---- DISPATCHER (CS): allowed on status/preview/mappings, 403 on mutating ----
                    active_user["current"] = cs_user
                    st_res = await ac.get("/api/v1/haravan/inventory/status")
                    assert st_res.status_code == 200
                    st_data = st_res.json()["data"]
                    assert st_data["arito_sql"]["connected"] is True
                    assert st_data["mappings"]["eligible_variants"] == 1

                    pv_res = await ac.post(
                        "/api/v1/haravan/inventory/preview",
                        json={"limit": 20, "only_changed": True, "fetch_live_haravan": True},
                    )
                    assert pv_res.status_code == 200
                    pv_data = pv_res.json()["data"]
                    assert pv_data["total_evaluated"] == 1
                    assert pv_data["changed_count"] == 1
                    assert pv_data["items"][0]["target_qty"] == 14
                    assert pv_data["items"][0]["variants"][0]["delta"] == 4

                    mp_res = await ac.get("/api/v1/haravan/inventory/mappings?search=290001230000")
                    assert mp_res.status_code == 200
                    assert mp_res.json()["data"]["total"] == 1

                    assert (
                        await ac.patch(
                            "/api/v1/haravan/inventory/settings", json={"auto_sync_enabled": True}
                        )
                    ).status_code == 403
                    assert (await ac.post("/api/v1/haravan/inventory/catalog/sync")).status_code == 403
                    assert (
                        await ac.post("/api/v1/haravan/inventory/sync", json={"dry_run": True})
                    ).status_code == 403

                    # ---- SUPER_ADMIN: allowed on all 6 endpoints ----
                    active_user["current"] = admin_user

                    # Toggle Live ON & back OFF, checking schema parity with GET /status
                    patch_on = await ac.patch(
                        "/api/v1/haravan/inventory/settings",
                        json={"auto_sync_enabled": True, "batch_size": 50},
                    )
                    assert patch_on.status_code == 200
                    setting_on = patch_on.json()["data"]
                    assert setting_on["auto_sync_enabled"] is True
                    assert setting_on["batch_size"] == 50
                    assert setting_on["updated_by"] == "super_admin"
                    assert set(setting_on.keys()) == set(st_data["setting"].keys())

                    patch_off = await ac.patch(
                        "/api/v1/haravan/inventory/settings",
                        json={"auto_sync_enabled": False},
                    )
                    assert patch_off.status_code == 200
                    assert patch_off.json()["data"]["auto_sync_enabled"] is False

                    # Catalog sync
                    cat_res = await ac.post("/api/v1/haravan/inventory/catalog/sync?full_sync=true")
                    assert cat_res.status_code == 200
                    assert cat_res.json()["success"] is True
                    assert cat_res.json()["data"]["products_scanned"] == 1

                    # Canary 1-5 SKU sync (live push)
                    canary_res = await ac.post(
                        "/api/v1/haravan/inventory/sync",
                        json={
                            "skus": [" 290001230000 "],
                            "dry_run": False,
                            "fetch_live_haravan": True,
                        },
                    )
                    assert canary_res.status_code == 200
                    c_json = canary_res.json()
                    assert c_json["success"] is True
                    assert c_json["data"]["pushed_variants"] == 1
                    assert c_json["data"]["dry_run"] is False
                    mock_push.assert_awaited_once()

                    # Validation & error formatting checks
                    bad_source = await ac.patch(
                        "/api/v1/haravan/inventory/settings",
                        json={"stock_source": "INVALID_SRC"},
                    )
                    assert bad_source.status_code == 422

                    blank_loc = await ac.patch(
                        "/api/v1/haravan/inventory/settings",
                        json={"location_name": "   "},
                    )
                    assert blank_loc.status_code == 200
                    assert blank_loc.json()["success"] is False
                    assert blank_loc.json()["error_code"] == "HARAVAN_INVENTORY_INVALID_SETTINGS"

                    blank_skus = await ac.post(
                        "/api/v1/haravan/inventory/sync",
                        json={"skus": ["   ", ""], "dry_run": False},
                    )
                    assert blank_skus.status_code == 200
                    assert blank_skus.json()["success"] is False
                    assert blank_skus.json()["error_code"] == "HARAVAN_INVENTORY_SYNC_ERROR"

                    # Catalog sync HaravanAPIError returns structured APIResponse.fail (not 500)
                    with patch.object(
                        haravan_inventory_sync_service.client,
                        "fetch_products_catalog",
                        new=AsyncMock(side_effect=HaravanAPIError(401, "Invalid Bearer token")),
                    ):
                        cat_err = await ac.post("/api/v1/haravan/inventory/catalog/sync")
                        assert cat_err.status_code == 200
                        assert cat_err.json()["success"] is False
                        assert cat_err.json()["error_code"] == "HARAVAN_CATALOG_SYNC_ERROR"
                        assert "Invalid Bearer token" in cat_err.json()["message"]
        finally:
            app.dependency_overrides.pop(get_db, None)
            app.dependency_overrides.pop(get_current_user, None)


# ==============================================================================
# 6. UI Static Security, Jinja2 Syntax & Tailwind Utility Verification
# ==============================================================================


class TestHaravanInventoryUIStaticChecks:
    def test_inventory_html_required_ids_jinja2_xss_zindex_and_tailwind_classes(self):
        html_path = TEMPLATES_DIR / "inventory.html"
        html = html_path.read_text(encoding="utf-8")

        # 1. Jinja2 parses cleanly
        env = Environment(loader=FileSystemLoader(str(TEMPLATES_DIR)))
        env.parse(html)

        # 2. Required panel, modal, and toggle IDs exist
        for required_id in (
            "haravan-inventory-banner",
            "modal-haravan-preview",
            "modal-haravan-canary",
            "toggle-hv-auto-sync",
            "btn-hv-catalog-sync",
            "btn-hv-preview",
            "btn-hv-canary",
            "hv-preview-tbody",
            "hv-canary-skus",
            "hv-canary-confirm",
        ):
            assert f'id="{required_id}"' in html, f"Missing element id='{required_id}' in inventory.html"

        # 3. Zero inline event handler template interpolations (XSS guard)
        inline_interp = re.findall(r'on\w+\s*=\s*"[^"]*\$\{[^"]*"', html)
        assert inline_interp == [], f"Found unsafe inline handler interpolation: {inline_interp}"

        # 4. escapeHtml used in Haravan preview & canary dynamic rendering
        hv_js_start = html.index("HARAVAN WEBSITE DIRECT INVENTORY SYNC PANEL")
        hv_js = html[hv_js_start:]
        assert "escapeHtml(" in hv_js
        assert "escapeHtml(item.sku" in hv_js
        assert "escapeHtml(item.product_name" in hv_js
        assert "escapeHtml(errMsg)" in hv_js

        # 5. Both Haravan modals have z-[10000]
        for modal_id in ("modal-haravan-preview", "modal-haravan-canary"):
            m = re.search(rf'id="{modal_id}"\s+class="([^"]+)"', html)
            assert m is not None
            assert "z-[10000]" in m.group(1).split(), f"{modal_id} missing z-[10000]"

        # 6. All utility classes used in the Haravan banner/modals exist in compiled tailwind.css
        css_text = (STATIC_DIR / "css" / "tailwind.css").read_text(encoding="utf-8")
        banner_start = html.index("<!-- Haravan Website Direct Inventory Sync Banner -->")
        banner_end = html.index("<!-- Store Branch Selector Tabs -->")
        modals_start = html.index("<!-- Haravan Inventory Preview (Dry-Run) Modal -->")
        modals_end = html.index("{% endblock %}")
        haravan_markup = html[banner_start:banner_end] + "\n" + html[modals_start:modals_end] + "\n" + hv_js

        extracted_classes = set()
        for m in re.finditer(r'class(?:Name)?\s*=\s*"([^"]+)"', haravan_markup):
            for tok in m.group(1).split():
                if "${" not in tok and "{" not in tok:
                    extracted_classes.add(tok)
        for m in re.finditer(r"className\s*=\s*'([^']+)'", haravan_markup):
            for tok in m.group(1).split():
                if "${" not in tok and "{" not in tok:
                    extracted_classes.add(tok)

        # `peer` is a Tailwind group-marker class (no standalone rule); all others must exist
        missing_classes = []
        for cls in sorted(extracted_classes):
            if cls == "peer":
                continue
            escaped = re.sub(r"([:\[\]/\.#%'])", r"\\\1", cls)
            if f".{escaped}" not in css_text and escaped not in css_text:
                missing_classes.append(cls)
        assert missing_classes == [], f"Tailwind utility classes missing in tailwind.css: {missing_classes}"


# ==============================================================================
# 7. Daily Audit & System Health Checks
# ==============================================================================


class TestHaravanInventoryHealthAndDailyAudit:
    @pytest.mark.asyncio
    async def test_daily_audit_haravan_inventory_sync_health_states(self, inv_db_factory):
        audit_svc = DailyAnomalyAuditService()

        async with inv_db_factory() as db:
            # 1. Clean DRY-RUN -> OK
            db.add(HaravanInventorySyncSetting(id="default", auto_sync_enabled=False))
            db.add(
                HaravanVariantMapping(
                    haravan_variant_id=95001,
                    haravan_product_id=9501,
                    sku="SKU-H1",
                    is_published=True,
                    sync_eligible=True,
                    last_sync_status="SUCCESS",
                )
            )
            await db.commit()

            finding_ok = await audit_svc.check_haravan_inventory_sync_health(db)
            assert finding_ok["check_code"] == "HARAVAN_INVENTORY_SYNC_HEALTH"
            assert finding_ok["severity"] == "OK"
            assert finding_ok["affected_count"] == 0

            # 2. Quarantined 422 SKIPPED variant -> WARNING
            db.add(
                HaravanVariantMapping(
                    haravan_variant_id=95002,
                    haravan_product_id=9502,
                    sku="SKU-H2",
                    is_published=True,
                    sync_eligible=False,
                    ineligible_reason="haravan_422: not tracked",
                    last_sync_status="SKIPPED",
                )
            )
            await db.commit()

            finding_warn = await audit_svc.check_haravan_inventory_sync_health(db)
            assert finding_warn["check_code"] == "HARAVAN_INVENTORY_SYNC_HEALTH"
            assert finding_warn["severity"] == "WARNING"
            assert finding_warn["affected_count"] == 1

            # 3. LIVE mode + last_error -> CRITICAL
            st = (
                await db.execute(
                    select(HaravanInventorySyncSetting).where(
                        HaravanInventorySyncSetting.id == "default"
                    )
                )
            ).scalar_one()
            st.auto_sync_enabled = True
            st.last_error = "Arito SQL connection refused"
            st.last_stock_sync_at = datetime.now(timezone.utc) - timedelta(hours=30)
            await db.commit()

            finding_crit = await audit_svc.check_haravan_inventory_sync_health(db)
            assert finding_crit["check_code"] == "HARAVAN_INVENTORY_SYNC_HEALTH"
            assert finding_crit["severity"] == "CRITICAL"
            assert finding_crit["affected_count"] >= 2

    @pytest.mark.asyncio
    async def test_system_health_preserves_5_background_workers_and_reports_haravan_inventory(
        self, inv_db_factory
    ):
        prev_err = haravan_inventory_sync_worker.last_error
        prev_fails = haravan_inventory_sync_worker.consecutive_failures
        try:
            haravan_inventory_sync_worker.last_error = None
            haravan_inventory_sync_worker.consecutive_failures = 0

            async with inv_db_factory() as db:
                health = await error_service.get_system_health(db)

            by_name = {c.name: c for c in health.components}
            assert "Background Sync Workers" in by_name
            assert "5 background workers" in by_name["Background Sync Workers"].details
            assert "Haravan Inventory Sync (Arito Direct)" in by_name
            assert by_name["Haravan Inventory Sync (Arito Direct)"].status == "UP"

            # When worker has error -> dedicated component turns DEGRADED while 5 workers stays intact
            haravan_inventory_sync_worker.last_error = "Arito SQL timeout"
            haravan_inventory_sync_worker.consecutive_failures = 2
            async with inv_db_factory() as db:
                degraded_health = await error_service.get_system_health(db)

            by_name_deg = {c.name: c for c in degraded_health.components}
            assert "5 background workers" in by_name_deg["Background Sync Workers"].details
            assert by_name_deg["Haravan Inventory Sync (Arito Direct)"].status == "DEGRADED"
            assert "Arito SQL timeout" in by_name_deg["Haravan Inventory Sync (Arito Direct)"].details
        finally:
            haravan_inventory_sync_worker.last_error = prev_err
            haravan_inventory_sync_worker.consecutive_failures = prev_fails


    @pytest.mark.asyncio
    async def test_no_idle_db_transaction_held_during_slow_haravan_or_arito_io(
        self, inv_db_factory
    ):
        """
        Regression test: ensure SQLAlchemy session has committed/released any open transaction
        BEFORE awaiting slow Haravan HTTP pagination, Arito SQL queries, inventory lookups,
        or Haravan inventory write calls (prevents PG `idle_in_transaction` connection close).
        """
        async with inv_db_factory() as db:
            await _seed_stores_and_web_channel(db)
            prod = Product(
                id="prod-idle-1",
                sku="290099990001",
                name="Sản phẩm Idle TX",
                unit="Cái",
                base_price=50000.0,
                conversion_rate=1.0,
                is_active=True,
            )
            db.add(prod)
            await db.commit()

        in_tx_states: Dict[str, bool] = {}

        async def _fake_catalog(*args, **kwargs):
            in_tx_states["catalog"] = active_db.in_transaction()
            return [
                {
                    "id": 999901,
                    "title": "Idle TX Product",
                    "published_scope": "web",
                    "updated_at": "2026-12-07T00:00:00Z",
                    "variants": [
                        {
                            "id": 888801,
                            "sku": "290099990001",
                            "title": "Default Title",
                            "inventory_management": "haravan",
                            "inventory_policy": "deny",
                        }
                    ],
                }
            ]

        async def _fake_arito(branch_codes, skus=None):
            in_tx_states[f"arito_{len(in_tx_states)}"] = active_db.in_transaction()
            return {("290099990001", "10001"): 5.0}

        async def _fake_inv_locs(location_id, variant_ids):
            in_tx_states["inv_locs"] = active_db.in_transaction()
            return {888801: {"variant_id": 888801, "qty_available": 2}}

        async def _fake_set_qty(**kwargs):
            in_tx_states["set_qty"] = active_db.in_transaction()
            return {"inventory": {"id": 1}}

        hv_client = MagicMock(spec=HaravanClient)
        hv_client.fetch_products_catalog = AsyncMock(side_effect=_fake_catalog)
        hv_client.fetch_inventory_locations = AsyncMock(side_effect=_fake_inv_locs)
        hv_client.set_inventory_quantities = AsyncMock(side_effect=_fake_set_qty)

        arito_client = MagicMock(spec=AritoSQLClient)
        arito_client.fetch_stock_by_branches = AsyncMock(side_effect=_fake_arito)
        arito_client.check_connection = AsyncMock(return_value={"connected": True})

        svc = HaravanInventorySyncService(client=hv_client, arito_client=arito_client)

        async with inv_db_factory() as active_db:
            cat_res = await svc.sync_catalog_mappings(active_db, full_sync=True)
            assert cat_res["success"] is True
            assert in_tx_states["catalog"] is False

            prev_res = await svc.preview_inventory(active_db, limit=10, fetch_live_haravan=True)
            assert prev_res["success"] is True
            assert in_tx_states["inv_locs"] is False

            sync_res = await svc.sync_inventory(
                active_db,
                skus=["290099990001"],
                dry_run=False,
                fetch_live_haravan=False,
                triggered_by="boss",
                reason="canary",
            )
            assert sync_res["success"] is True
            assert sync_res["pushed_variants"] == 1
            assert in_tx_states["set_qty"] is False
            arito_calls = [v for k, v in in_tx_states.items() if k.startswith("arito_")]
            assert len(arito_calls) == 2 and all(v is False for v in arito_calls)

    @pytest.mark.asyncio
    async def test_evaluate_targets_uses_full_branch_arito_scan_above_sku_threshold(
        self, inv_db_factory
    ):
        """
        Full-catalog evaluations (>50 SKUs) must call Arito with `skus=None` (1 fast scan),
        while targeted evaluations (<=50 SKUs) pass the exact SKU filter list.
        """
        hv_client = MagicMock(spec=HaravanClient)
        arito_client = MagicMock(spec=AritoSQLClient)
        arito_calls: List[Optional[List[str]]] = []

        async def _record_arito(branch_codes, skus=None):
            arito_calls.append(list(skus) if skus is not None else None)
            return {("290055000001", "10001"): 8.0}

        arito_client.fetch_stock_by_branches = AsyncMock(side_effect=_record_arito)
        svc = HaravanInventorySyncService(client=hv_client, arito_client=arito_client)

        async with inv_db_factory() as db:
            await _seed_stores_and_web_channel(db)
            for idx in range(55):
                sku_code = f"290055{idx:06d}"
                prod = Product(
                    id=f"p-bulk-{idx}",
                    sku=sku_code,
                    name=f"Sản phẩm {idx}",
                    base_price=50000.0,
                    is_active=True,
                )
                db.add(prod)
                db.add(
                    HaravanVariantMapping(
                        haravan_variant_id=700000 + idx,
                        haravan_product_id=600000 + idx,
                        sku=sku_code,
                        product_id=prod.id,
                        is_published=True,
                        sync_eligible=True,
                    )
                )
            await db.commit()

            # 55 SKUs (>50 threshold) via limit=60 -> single full-branch scan (skus=None)
            prev_full = await svc.preview_inventory(db, limit=60, fetch_live_haravan=False)
            assert prev_full["success"] is True
            assert len(arito_calls) == 1
            assert arito_calls[0] is None

            # Targeted 2-SKU evaluation (<=50 threshold) -> explicit SKU list passed
            prev_small = await svc.preview_inventory(
                db, skus=["290055000001", "290055000002"], fetch_live_haravan=False
            )
            assert prev_small["success"] is True
            assert len(arito_calls) == 2
            assert arito_calls[1] == ["290055000001", "290055000002"]

    @pytest.mark.parametrize(
        "err_body",
        [
            '{"errors":"Dữ liệu không hợp lệ"}',
            '{"errors":"Kho điều chỉnh không hợp lệ"}',
        ],
    )
    @pytest.mark.asyncio
    async def test_global_422_location_or_schema_error_does_not_quarantine_variants(
        self, inv_db_factory, err_body
    ):
        """Global HTTP 422 errors (schema/location) fail the batch without splitting or quarantining variants."""
        hv_client = MagicMock(spec=HaravanClient)
        hv_client.set_inventory_quantities = AsyncMock(
            side_effect=HaravanAPIError(
                status_code=422,
                message=f"Haravan API HTTP 422: {err_body}",
                response_body=err_body,
            )
        )
        arito_client = MagicMock(spec=AritoSQLClient)
        arito_client.fetch_stock_by_branches = AsyncMock(
            return_value={
                ("SKU-G1", "10001"): 3.0,
                ("SKU-G2", "10001"): 4.0,
            }
        )
        svc = HaravanInventorySyncService(client=hv_client, arito_client=arito_client)

        async with inv_db_factory() as db:
            await _seed_stores_and_web_channel(db)
            for idx, (sku, vid, pid) in enumerate(
                [("SKU-G1", 80001, 8001), ("SKU-G2", 80002, 8002)], start=1
            ):
                p = Product(id=f"p-g-{idx}", sku=sku, name=f"Prod {sku}", base_price=50000.0, is_active=True)
                db.add(p)
                db.add(
                    HaravanVariantMapping(
                        haravan_variant_id=vid,
                        haravan_product_id=pid,
                        sku=sku,
                        product_id=p.id,
                        is_published=True,
                        sync_eligible=True,
                    )
                )
            await db.commit()

            res = await svc.sync_inventory(db, dry_run=False, triggered_by="qa")
            assert res["success"] is False
            assert res["pushed_variants"] == 0
            assert res["skipped_ineligible"] == 0
            assert res["failed_variants"] == 2
            hv_client.set_inventory_quantities.assert_awaited_once()

            rows = (
                await db.execute(
                    select(HaravanVariantMapping).order_by(HaravanVariantMapping.haravan_variant_id.asc())
                )
            ).scalars().all()
            assert all(r.sync_eligible is True for r in rows)
            assert all(r.last_sync_status == "ERROR" for r in rows)
            assert all(err_body in (r.last_sync_error or "") for r in rows)

    @pytest.mark.asyncio
    async def test_empty_debounced_hook_skips_sync_log_and_busy_lock_requeues(
        self, inv_db_factory
    ):
        """No-op debounced_hook syncs skip writing empty SyncLog rows, and busy lock defers/re-queues SKUs."""
        hv_client = MagicMock(spec=HaravanClient)
        hv_client.set_inventory_quantities = AsyncMock()
        arito_client = MagicMock(spec=AritoSQLClient)
        arito_client.fetch_stock_by_branches = AsyncMock(
            return_value={("SKU-NOOP", "10001"): 5.0}
        )
        svc = HaravanInventorySyncService(client=hv_client, arito_client=arito_client)

        async with inv_db_factory() as db:
            await _seed_stores_and_web_channel(db)
            prod = Product(
                id="p-noop", sku="SKU-NOOP", name="Sản phẩm Noop", base_price=50000.0, is_active=True
            )
            db.add(prod)
            db.add(
                HaravanVariantMapping(
                    haravan_variant_id=90001,
                    haravan_product_id=9001,
                    sku="SKU-NOOP",
                    product_id=prod.id,
                    is_published=True,
                    sync_eligible=True,
                    last_pushed_qty=5,
                    last_haravan_qty=5,
                )
            )
            db.add(
                HaravanInventorySyncSetting(
                    id="default",
                    auto_sync_enabled=True,
                    stock_source="ARITO_DIRECT",
                    location_id=476571,
                    source_store_codes=list(DEFAULT_SOURCE_STORE_CODES),
                )
            )
            await db.commit()

            # 1. No-op debounced hook -> success, 0 pushed, 0 SyncLog rows created
            res = await svc.sync_inventory(
                db,
                skus=["SKU-NOOP"],
                dry_run=False,
                reason="debounced_hook",
                triggered_by="DEBOUNCE_HOOK",
            )
            assert res["success"] is True
            assert res["changed_variants"] == 0
            assert res["pushed_variants"] == 0
            hv_client.set_inventory_quantities.assert_not_awaited()
            sync_logs = (
                await db.execute(
                    select(SyncLog).where(SyncLog.sync_type == HARAVAN_INVENTORY_SYNC_TYPE)
                )
            ).scalars().all()
            assert len(sync_logs) == 0

        # 2. _run_debounced_flush re-queues SKUs once if advisory lock is busy, then completes
        svc._pending_debounced_skus.update(["SKU-NOOP"])
        call_skus: List[List[str]] = []

        async def _fake_sync(session, **kwargs):
            call_skus.append(list(kwargs.get("skus") or []))
            if len(call_skus) == 1:
                return {"success": True, "skipped": True, "reason": "another_sync_running"}
            return {"success": True, "pushed_variants": 1}

        with (
            patch("app.modules.haravan.inventory_sync_service.AsyncSessionLocal", inv_db_factory),
            patch("app.modules.haravan.inventory_sync_service.asyncio.sleep", new=AsyncMock()),
            patch.object(svc, "sync_inventory", side_effect=_fake_sync),
        ):
            await svc._run_debounced_flush()

        assert call_skus == [["SKU-NOOP"], ["SKU-NOOP"]]
        assert svc._pending_debounced_skus == set()

    @pytest.mark.asyncio
    async def test_list_mappings_ignores_overlong_numeric_search_without_bigint_overflow_and_status_backfills_worker_last_sync(
        self, inv_db_factory
    ):
        """Overlong numeric search (>18 digits) avoids BIGINT overflow, and get_status backfills worker.last_sync_time from DB."""
        hv_client = MagicMock(spec=HaravanClient)
        arito_client = MagicMock(spec=AritoSQLClient)
        svc = HaravanInventorySyncService(client=hv_client, arito_client=arito_client)

        async with inv_db_factory() as db:
            ts = datetime(2026, 12, 7, 12, 0, 0, tzinfo=timezone.utc)
            db.add(
                HaravanInventorySyncSetting(
                    id="default",
                    auto_sync_enabled=True,
                    stock_source="ARITO_DIRECT",
                    location_id=476571,
                    source_store_codes=list(DEFAULT_SOURCE_STORE_CODES),
                    last_stock_sync_at=ts,
                )
            )
            await db.commit()

            # Overlong 25-digit number must not trigger integer cast / BIGINT overflow
            search_res = await svc.list_mappings(db, search="9" * 25)
            assert search_res["total"] == 0
            assert search_res["items"] == []

            prev_worker_ts = haravan_inventory_sync_worker.last_sync_time
            haravan_inventory_sync_worker.last_sync_time = None
            try:
                status_res = await svc.get_status(db, include_arito_check=False)
            finally:
                haravan_inventory_sync_worker.last_sync_time = prev_worker_ts

            assert status_res["worker"]["last_sync_time"] == ts.isoformat()
