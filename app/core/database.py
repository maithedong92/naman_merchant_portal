import asyncio
from contextlib import asynccontextmanager
from typing import AsyncGenerator, Optional
from sqlalchemy import text
from sqlalchemy.ext.asyncio import (
    AsyncEngine,
    AsyncSession,
    async_sessionmaker,
    create_async_engine,
)
from sqlalchemy.orm import DeclarativeBase
from sqlalchemy.pool import StaticPool
from app.core.config import get_settings

settings = get_settings()

# Configure async engine (SQLite for isolated tests, pooled PostgreSQL for runtime)
_is_sqlite = str(settings.DATABASE_URL).startswith("sqlite")
if _is_sqlite:
    engine = create_async_engine(
        settings.DATABASE_URL,
        echo=settings.DB_ECHO,
        connect_args={"check_same_thread": False},
        poolclass=StaticPool,
    )
else:
    engine = create_async_engine(
        settings.DATABASE_URL,
        echo=settings.DB_ECHO,
        pool_size=settings.DB_POOL_SIZE,
        max_overflow=settings.DB_MAX_OVERFLOW,
        pool_pre_ping=True,
        pool_recycle=1800,
        pool_timeout=30,
        connect_args={
            "command_timeout": 30,
            "server_settings": {"statement_timeout": "30000"},
        },
    )

# Async session factory
AsyncSessionLocal = async_sessionmaker(
    bind=engine,
    class_=AsyncSession,
    expire_on_commit=False,
    autocommit=False,
    autoflush=False,
)


class Base(DeclarativeBase):
    """Base model class for all SQLAlchemy ORM models."""
    pass


async def get_db() -> AsyncGenerator[AsyncSession, None]:
    """Dependency for providing an async database session per request."""
    async with AsyncSessionLocal() as session:
        try:
            yield session
            if session.in_transaction():
                if session.is_active:
                    await session.commit()
                else:
                    await session.rollback()
        except Exception:
            try:
                await session.rollback()
            except Exception:
                pass
            raise
        finally:
            await session.close()


async def get_optional_db() -> AsyncGenerator[Optional[AsyncSession], None]:
    """Dependency for providing an async DB session, or None if DB is unavailable."""
    try:
        session = AsyncSessionLocal()
    except Exception:
        yield None
        return

    try:
        yield session
        if session.in_transaction():
            if session.is_active:
                await session.commit()
            else:
                await session.rollback()
    except Exception:
        try:
            await session.rollback()
        except Exception:
            pass
        raise
    finally:
        await session.close()


@asynccontextmanager
async def pg_advisory_lock(
    lock_key: int,
    db: Optional[AsyncSession] = None,
    *,
    blocking: bool = False,
    fallback_for_mock: bool = False,
) -> AsyncGenerator[bool, None]:
    """
    Acquire a PostgreSQL session-level advisory lock on a DEDICATED AUTOCOMMIT connection
    so session commit()/rollback() on `db` never releases the underlying pooled connection
    while the lock is still held. Always unlocks on the same connection, and invalidates
    the connection if unlock fails so a locked connection can never leak back to the pool.
    """
    bind = getattr(db, "bind", None) if db is not None else engine
    dialect_name = getattr(getattr(bind, "dialect", None), "name", None) if bind is not None else None

    if isinstance(bind, AsyncEngine):
        if dialect_name != "postgresql":
            yield True
            return
        async with bind.connect() as raw_conn:
            lock_conn = await raw_conn.execution_options(isolation_level="AUTOCOMMIT")
            sql = "SELECT pg_advisory_lock(:key)" if blocking else "SELECT pg_try_advisory_lock(:key)"
            res = await lock_conn.execute(text(sql), {"key": lock_key})
            acquired = True if blocking else bool(res.scalar())
            if not acquired:
                yield False
                return
            try:
                yield True
            finally:
                unlock_task = asyncio.create_task(
                    lock_conn.execute(text("SELECT pg_advisory_unlock(:key)"), {"key": lock_key})
                )
                try:
                    await asyncio.wait_for(unlock_task, timeout=3.0)
                except BaseException as unlock_exc:
                    if not unlock_task.done():
                        unlock_task.cancel()
                        try:
                            await unlock_task
                        except BaseException:
                            pass
                    try:
                        await raw_conn.invalidate()
                    except BaseException:
                        pass
                    if not isinstance(unlock_exc, Exception):
                        raise
        return

    # Non-AsyncEngine bind (unit tests using MagicMock/AsyncMock sessions)
    if db is not None and (dialect_name == "postgresql" or fallback_for_mock):
        sql = "SELECT pg_advisory_lock(:key)" if blocking else "SELECT pg_try_advisory_lock(:key)"
        res = await db.execute(text(sql), {"key": lock_key})
        acquired = True if blocking else bool(res.scalar())
        if not acquired:
            yield False
            return
        try:
            yield True
        finally:
            try:
                await db.execute(text("SELECT pg_advisory_unlock(:key)"), {"key": lock_key})
            except Exception:
                pass
        return

    yield True

