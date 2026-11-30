from typing import AsyncGenerator, Optional
from sqlalchemy.ext.asyncio import (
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

