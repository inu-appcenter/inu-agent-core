"""SQLAlchemy async 엔진·세션 수명주기 관리."""
from __future__ import annotations

from typing import AsyncGenerator, Optional

from sqlalchemy import event, text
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
    from app.db import crawl_models, models  # noqa: F401
    from app.verify import subscription_models  # noqa: F401

    _engine = _create_engine(target)
    _sessionmaker = async_sessionmaker(_engine, class_=AsyncSession, expire_on_commit=False)
    _active_url = target

    dialect = "sqlite" if target.startswith("sqlite") else "postgresql"
    async with _engine.begin() as conn:
        if dialect == "postgresql":
            await conn.execute(text("CREATE EXTENSION IF NOT EXISTS vector"))
            await conn.execute(text("CREATE EXTENSION IF NOT EXISTS pg_trgm"))
        await conn.run_sync(Base.metadata.create_all)
        if dialect == "postgresql":
            await conn.execute(
                text(
                    "ALTER TABLE agent_profiles "
                    "ADD COLUMN IF NOT EXISTS autonomy_level VARCHAR(24) NOT NULL DEFAULT 'confirm_all'"
                )
            )
            await conn.execute(
                text(
                    "ALTER TABLE notice_structured_cache "
                    "ADD COLUMN IF NOT EXISTS actionable BOOLEAN NOT NULL DEFAULT FALSE"
                )
            )
            # Stage 1~3 proactive upgrade idempotent schema expansion
            for stmt in (
                "ALTER TABLE agent_profiles ADD COLUMN IF NOT EXISTS campus_snapshot_opt_in BOOLEAN NOT NULL DEFAULT FALSE",
                "ALTER TABLE agent_profiles ADD COLUMN IF NOT EXISTS quiet_hours_enabled BOOLEAN NOT NULL DEFAULT TRUE",
                "ALTER TABLE agent_messages ADD COLUMN IF NOT EXISTS delivery_status VARCHAR(16) NOT NULL DEFAULT 'DELIVERED'",
                "ALTER TABLE agent_messages ADD COLUMN IF NOT EXISTS scheduled_for TIMESTAMPTZ",
                "ALTER TABLE agent_memories ADD COLUMN IF NOT EXISTS source VARCHAR(16) NOT NULL DEFAULT 'MANUAL'",
                "ALTER TABLE agent_memories ADD COLUMN IF NOT EXISTS memory_type VARCHAR(20) NOT NULL DEFAULT 'FACT'",
                "ALTER TABLE agent_memories ADD COLUMN IF NOT EXISTS embedding HALFVEC(1024)",
                "ALTER TABLE notice_structured_cache ADD COLUMN IF NOT EXISTS events_json JSONB NOT NULL DEFAULT '[]'::jsonb",
                "ALTER TABLE notice_structured_cache ADD COLUMN IF NOT EXISTS eligibility_json JSONB NOT NULL DEFAULT '{}'::jsonb",
                "ALTER TABLE notice_structured_cache ADD COLUMN IF NOT EXISTS apply_url VARCHAR(600) NOT NULL DEFAULT ''",
                "ALTER TABLE notice_structured_cache ADD COLUMN IF NOT EXISTS content_hash VARCHAR(64) NOT NULL DEFAULT ''",
                "ALTER TABLE notice_structured_cache ADD COLUMN IF NOT EXISTS is_result_notice BOOLEAN NOT NULL DEFAULT FALSE",
                "ALTER TABLE notice_structured_cache ADD COLUMN IF NOT EXISTS embedding HALFVEC(1024)",
                "CREATE INDEX IF NOT EXISTS ix_agent_messages_delivery_status ON agent_messages (delivery_status)",
                "CREATE INDEX IF NOT EXISTS ix_agent_messages_scheduled_for ON agent_messages (scheduled_for)",
                "CREATE INDEX IF NOT EXISTS idx_notice_cache_embedding_hnsw ON notice_structured_cache USING hnsw (embedding halfvec_cosine_ops) WITH (m = 16, ef_construction = 64)",
                "CREATE INDEX IF NOT EXISTS idx_agent_memories_embedding_hnsw ON agent_memories USING hnsw (embedding halfvec_cosine_ops) WITH (m = 16, ef_construction = 64)",
                # Stage 4 universal watch engine idempotent schema expansion
                "ALTER TABLE agent_jobs ADD COLUMN IF NOT EXISTS execution_side VARCHAR(16) NOT NULL DEFAULT 'SERVER'",
                "ALTER TABLE agent_jobs ADD COLUMN IF NOT EXISTS interval_minutes INTEGER",
                "ALTER TABLE agent_jobs ADD COLUMN IF NOT EXISTS weekdays_json JSONB NOT NULL DEFAULT '[]'::jsonb",
                "ALTER TABLE agent_jobs ADD COLUMN IF NOT EXISTS one_shot BOOLEAN NOT NULL DEFAULT FALSE",
                "ALTER TABLE agent_jobs ADD COLUMN IF NOT EXISTS expires_at TIMESTAMPTZ",
                "ALTER TABLE agent_jobs ADD COLUMN IF NOT EXISTS last_digest_hash VARCHAR(64)",
                "ALTER TABLE agent_jobs ADD COLUMN IF NOT EXISTS last_summary VARCHAR(300)",
                "ALTER TABLE agent_jobs ADD COLUMN IF NOT EXISTS last_triggered_at TIMESTAMPTZ",
                "CREATE INDEX IF NOT EXISTS ix_agent_jobs_expires_at ON agent_jobs (expires_at)",
            ):
                await conn.execute(text(stmt))
            await conn.execute(
                text("CREATE INDEX IF NOT EXISTS idx_crawl_pages_title_trgm ON crawl_pages USING GIN (title gin_trgm_ops)")
            )
            await conn.execute(
                text("CREATE INDEX IF NOT EXISTS idx_crawl_chunks_text_trgm ON crawl_chunks USING GIN (chunk_text gin_trgm_ops)")
            )
            await conn.execute(
                text(
                    "CREATE INDEX IF NOT EXISTS idx_crawl_chunks_embedding_hnsw "
                    "ON crawl_chunks USING hnsw (embedding halfvec_cosine_ops) "
                    "WITH (m = 16, ef_construction = 64)"
                )
            )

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
