import asyncio
from datetime import datetime, timezone
import json
from unittest.mock import AsyncMock, MagicMock, patch

import pytest
import pytest_asyncio
from sqlalchemy.ext.asyncio import AsyncEngine, AsyncSession, async_sessionmaker, create_async_engine

from app.core.config import Settings
from app.core.database import Base, pg_advisory_lock
from app.models.channel import Channel
from app.models.order import UnifiedOrder, UnifiedOrderStatus
from app.models.store import Store
from app.modules.shopeemart.adapter import ShopeeMartChannelAdapter
from app.modules.shopeemart.service import ShopeeMartClient, shopeemart_client
from app.services.shopeemart_sync_worker import ShopeeMartSyncWorker


@pytest_asyncio.fixture
async def db_session():
    """Isolated in-memory SQLite async session per test."""
    engine = create_async_engine("sqlite+aiosqlite:///:memory:", echo=False)
    async with engine.begin() as conn:
        await conn.run_sync(Base.metadata.create_all)

    session_factory = async_sessionmaker(engine, class_=AsyncSession, expire_on_commit=False)
    async with session_factory() as session:
        yield session

    await engine.dispose()


def _make_fake_pg_engine(*, lock_acquired: bool = True, unlock_raises: bool = False):
    """Build a fake Postgres AsyncEngine tracking exact AUTOCOMMIT lock/unlock calls."""
    events = []
    lock_conn = MagicMock()

    async def _lock_execute(stmt, params=None):
        sql = str(stmt)
        events.append(("lock_conn.execute", sql, dict(params or {})))
        if "pg_advisory_unlock" in sql and unlock_raises:
            raise RuntimeError("unlock failed")
        res = MagicMock()
        res.scalar.return_value = lock_acquired
        return res

    lock_conn.execute = AsyncMock(side_effect=_lock_execute)

    raw_conn = MagicMock()

    async def _exec_opts(**kwargs):
        events.append(("raw_conn.execution_options", kwargs))
        return lock_conn

    async def _invalidate():
        events.append(("raw_conn.invalidate",))

    raw_conn.execution_options = AsyncMock(side_effect=_exec_opts)
    raw_conn.invalidate = AsyncMock(side_effect=_invalidate)

    class _ConnCM:
        async def __aenter__(self):
            events.append(("engine.connect.enter",))
            return raw_conn

        async def __aexit__(self, exc_type, exc, tb):
            events.append(("engine.connect.exit",))
            return False

    fake_engine = MagicMock(spec=AsyncEngine)
    fake_engine.dialect = MagicMock()
    fake_engine.dialect.name = "postgresql"
    fake_engine.connect.return_value = _ConnCM()

    fake_db = MagicMock(spec=AsyncSession)
    fake_db.bind = fake_engine
    fake_db.commit = AsyncMock(side_effect=lambda: events.append(("db.commit",)))
    fake_db.rollback = AsyncMock(side_effect=lambda: events.append(("db.rollback",)))
    return fake_db, fake_engine, lock_conn, raw_conn, events


@pytest.mark.asyncio
async def test_pg_advisory_lock_uses_same_autocommit_connection_across_commits():
    fake_db, fake_engine, lock_conn, raw_conn, events = _make_fake_pg_engine(lock_acquired=True)

    async with pg_advisory_lock(20261124, fake_db) as acquired:
        assert acquired is True
        await fake_db.rollback()
        await fake_db.commit()

    fake_engine.connect.assert_called_once()
    lock_conn.execute.assert_awaited()
    assert [e[0] for e in events] == [
        "engine.connect.enter",
        "raw_conn.execution_options",
        "lock_conn.execute",
        "db.rollback",
        "db.commit",
        "lock_conn.execute",
        "engine.connect.exit",
    ]
    assert events[1][1] == {"isolation_level": "AUTOCOMMIT"}
    assert "pg_try_advisory_lock" in events[2][1]
    assert events[2][2] == {"key": 20261124}
    assert "pg_advisory_unlock" in events[5][1]
    assert events[5][2] == {"key": 20261124}
    raw_conn.invalidate.assert_not_awaited()
    fake_db.execute.assert_not_called()


@pytest.mark.asyncio
async def test_pg_advisory_lock_invalidates_connection_when_unlock_fails():
    fake_db, _, _, raw_conn, _ = _make_fake_pg_engine(lock_acquired=True, unlock_raises=True)

    async with pg_advisory_lock(20261124, fake_db) as acquired:
        assert acquired is True

    raw_conn.invalidate.assert_awaited_once()


@pytest.mark.asyncio
async def test_pg_advisory_lock_returns_false_and_skips_unlock_when_busy():
    fake_db, _, lock_conn, raw_conn, _ = _make_fake_pg_engine(lock_acquired=False)

    async with pg_advisory_lock(20261124, fake_db) as acquired:
        assert acquired is False

    lock_conn.execute.assert_awaited_once()
    assert "pg_try_advisory_lock" in str(lock_conn.execute.await_args.args[0])
    raw_conn.invalidate.assert_not_awaited()


@pytest.mark.asyncio
async def test_shopeemart_sync_worker_default_30s_interval_and_window_cadence():
    assert Settings().SHOPEEMART_POLL_INTERVAL_SECONDS == 30

    worker = ShopeeMartSyncWorker()
    worker.settings = Settings(SHOPEEMART_POLL_INTERVAL_SECONDS=30)
    worker._is_running = True
    worker._stop_event = asyncio.Event()

    seen_hours_back = []
    seen_timeouts = []

    async def _fake_sync_once(*, hours_back: int = 24):
        seen_hours_back.append(hours_back)
        if len(seen_hours_back) >= 2:
            worker._is_running = False
            worker._stop_event.set()
        return {"success": True}

    async def _fake_wait_for(awaitable, timeout):
        seen_timeouts.append(timeout)
        if worker._stop_event.is_set():
            await awaitable
            return True
        # Cancel wait immediately on cycle 1 without sleeping 30s
        if hasattr(awaitable, "close"):
            awaitable.close()
        raise asyncio.TimeoutError

    with (
        patch.object(worker, "sync_once", side_effect=_fake_sync_once),
        patch("app.services.shopeemart_sync_worker.asyncio.wait_for", side_effect=_fake_wait_for),
    ):
        await worker._run_loop()

    assert seen_hours_back == [24, 2]
    assert seen_timeouts[0] == 30


@pytest.mark.asyncio
async def test_poll_recent_orders_paginates_and_skips_terminal_orders(db_session: AsyncSession):
    ch = Channel(id="ch-sm-poll", code="SHOPEEMART", name="ShopeeMart", is_active=True)
    store = Store(id="st-sm-poll", code="10001", name="Thao Dien", is_active=True)
    db_session.add_all([ch, store])
    await db_session.flush()

    now = datetime.now(timezone.utc)
    db_session.add_all([
        UnifiedOrder(
            id="ord-done",
            order_code="NAM-SM-DONE",
            channel_id=ch.id,
            store_id=store.id,
            channel_order_id="SN_DONE",
            status=UnifiedOrderStatus.DELIVERED,
            order_time=now,
        ),
        UnifiedOrder(
            id="ord-cancel",
            order_code="NAM-SM-CANCEL",
            channel_id=ch.id,
            store_id=store.id,
            channel_order_id="SN_CANCEL",
            status=UnifiedOrderStatus.CANCELLED,
            order_time=now,
        ),
        UnifiedOrder(
            id="ord-active",
            order_code="NAM-SM-ACTIVE",
            channel_id=ch.id,
            store_id=store.id,
            channel_order_id="SN_ACTIVE",
            status=UnifiedOrderStatus.PREPARING,
            order_time=now,
        ),
    ])
    await db_session.commit()

    adapter = ShopeeMartChannelAdapter()
    captured_sns = []
    seen_cursors = []

    async def _fake_get_order_list(*, shop_id=None, cursor=None, **kwargs):
        seen_cursors.append(cursor)
        if not cursor:
            return {
                "response": {
                    "order_list": [
                        {"order_sn": "SN_DONE", "order_status": "COMPLETED"},
                        {"order_sn": "SN_CANCEL", "order_status": "CANCELLED"},
                    ],
                    "more": True,
                    "next_cursor": "cursor-page-2",
                }
            }
        return {
            "response": {
                "order_list": [
                    {"order_sn": "SN_ACTIVE", "order_status": "SHIPPED"},
                    {"order_sn": "SN_NEW", "order_status": "READY_TO_SHIP"},
                ],
                "more": False,
                "next_cursor": "",
            }
        }

    async def _fake_webhook(headers, raw_body, db):
        data = json.loads(raw_body.decode("utf-8"))["data"]
        captured_sns.append(data["order_sn"])
        return {"code": 0, "created": data["order_sn"] == "SN_NEW"}

    with (
        patch.object(ShopeeMartClient, "is_configured", True),
        patch.object(shopeemart_client, "hydrate_from_db", new=AsyncMock()),
        patch.object(shopeemart_client, "_pick_best_shop_id", side_effect=lambda s: s),
        patch.object(shopeemart_client, "get_order_list", side_effect=_fake_get_order_list),
        patch.object(adapter, "handle_order_webhook", side_effect=_fake_webhook),
    ):
        res = await adapter.poll_recent_orders(db=db_session, shop_id="1925850293", hours_back=2)

    assert seen_cursors == [None, "cursor-page-2"]
    assert captured_sns == ["SN_ACTIVE", "SN_NEW"]
    assert res["total_checked"] == 4
    assert res["newly_created"] == 1
    assert res["status_synced"] == 1
    assert res["has_errors"] is False
