"""SQLAlchemy async 엔진·세션 수명주기 관리."""
from __future__ import annotations

from typing import AsyncGenerator, Optional

from sqlalchemy import event
from sqlalchemy.ext.asyncio import (
    AsyncEngine,
    AsyncSession,
    async_sessionmaker,
    create_async_engine,
)
from sqlalchemy.orm import DeclarativeBase
from sqlalchemy.pool import StaticPool

from app.core.config import settings
from app.core.logging import logger


class Base(DeclarativeBase):
    pass


_engine: Optional[AsyncEngine] = None
_sessionmaker: Optional[async_sessionmaker[AsyncSession]] = None
_active_url: Optional[str] = None


def is_db_enabled(url: Optional[str] = None) -> bool:
    target = settings.DATABASE_URL if url is None else url
    return bool((target or "").strip())


def _enable_sqlite_foreign_keys(engine: AsyncEngine) -> None:
    @event.listens_for(engine.sync_engine, "connect")
    def _set_sqlite_pragma(dbapi_connection, _connection_record):
        cursor = dbapi_connection.cursor()
        cursor.execute("PRAGMA foreign_keys=ON")
        cursor.close()


def _create_engine(url: str) -> AsyncEngine:
    is_sqlite = url.startswith("sqlite")
    kwargs: dict = {"echo": False, "future": True}
    if is_sqlite:
        kwargs["connect_args"] = {"check_same_thread": False}
        if ":memory:" in url:
            kwargs["poolclass"] = StaticPool
    else:
        kwargs["pool_pre_ping"] = True
        kwargs["pool_size"] = 5
        kwargs["max_overflow"] = 10
    engine = create_async_engine(url, **kwargs)
    if is_sqlite:
        _enable_sqlite_foreign_keys(engine)
    return engine


async def init_db(url: Optional[str] = None) -> bool:
    """DATABASE_URL이 설정된 경우 엔진을 만들고 스키마를 준비한다."""
    global _engine, _sessionmaker, _active_url
    target = (settings.DATABASE_URL if url is None else url).strip()
    if not target:
        logger.info("[DB] DATABASE_URL 미설정 — 영속 DB 비활성화(기존 무상태 모드 유지)")
        return False

    if _engine is not None and _active_url == target:
        return True
    if _engine is not None:
        await close_db()

    # 모델이 Base.metadata에 등록되도록 여기서 import
    from app.db import models  # noqa: F401

    _engine = _create_engine(target)
    _sessionmaker = async_sessionmaker(_engine, class_=AsyncSession, expire_on_commit=False)
    _active_url = target

    async with _engine.begin() as conn:
        await conn.run_sync(Base.metadata.create_all)

    dialect = "sqlite" if target.startswith("sqlite") else "postgresql"
    logger.info(f"[DB] 영속 DB 초기화 완료 (dialect={dialect})")
    return True


async def close_db() -> None:
    global _engine, _sessionmaker, _active_url
    if _engine is not None:
        await _engine.dispose()
    _engine = None
    _sessionmaker = None
    _active_url = None


def get_sessionmaker() -> Optional[async_sessionmaker[AsyncSession]]:
    return _sessionmaker


async def get_db_session() -> AsyncGenerator[AsyncSession, None]:
    """FastAPI Depends용 세션 제너레이터."""
    if _sessionmaker is None:
        if is_db_enabled():
            await init_db()
    if _sessionmaker is None:
        from fastapi import HTTPException

        raise HTTPException(status_code=503, detail="영속 데이터베이스가 설정되지 않았습니다.")
    async with _sessionmaker() as session:
        yield session
