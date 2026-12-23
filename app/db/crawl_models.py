"""인천대학교 패밀리·학과 사이트 통합 검색 크롤러 ORM 모델.

운영(PostgreSQL 16 + pgvector halfvec + pg_trgm)과 단위 테스트(SQLite aiosqlite) 양쪽에서 동작한다.
"""
from __future__ import annotations

from datetime import datetime, timezone
import json
from typing import Any, Dict, List, Optional

from sqlalchemy import (
    JSON,
    BigInteger,
    Boolean,
    DateTime,
    ForeignKey,
    Index,
    Integer,
    SmallInteger,
    String,
    Text,
    UniqueConstraint,
)
from sqlalchemy.orm import Mapped, mapped_column, relationship
from sqlalchemy.types import TypeDecorator, UserDefinedType

from app.db.base import Base


def _utcnow() -> datetime:
    return datetime.now(timezone.utc)


class _PgHalfVec(UserDefinedType):
    """PostgreSQL pgvector halfvec(dim) DDL 타입."""

    cache_ok = True

    def __init__(self, dim: int = 1024) -> None:
        self.dim = int(dim)

    def get_col_spec(self, **kw: Any) -> str:
        return f"HALFVEC({self.dim})"


class HalfVecType(TypeDecorator):
    """PostgreSQL에서는 halfvec(dim), SQLite 등 기타 방언에서는 JSON 배열로 저장한다."""

    impl = JSON
    cache_ok = True

    def __init__(self, dim: int = 1024) -> None:
        super().__init__()
        self.dim = int(dim)

    def load_dialect_impl(self, dialect: Any) -> Any:
        if dialect.name == "postgresql":
            return dialect.type_descriptor(_PgHalfVec(self.dim))
        return dialect.type_descriptor(JSON())

    def process_bind_param(self, value: Optional[List[float]], dialect: Any) -> Any:
        if value is None:
            return None
        nums = [float(x) for x in value]
        if dialect.name == "postgresql":
            return "[" + ",".join(f"{x:.6f}" for x in nums) + "]"
        return nums

    def process_result_value(self, value: Any, dialect: Any) -> Optional[List[float]]:
        if value is None:
            return None
        if isinstance(value, str):
            raw = value.strip()
            if not raw:
                return None
            if raw.startswith("[") and raw.endswith("]"):
                inner = raw[1:-1].strip()
                if not inner:
                    return []
                return [float(part) for part in inner.split(",")]
            parsed = json.loads(raw)
            return [float(x) for x in parsed] if isinstance(parsed, list) else None
        if isinstance(value, (list, tuple)):
            return [float(x) for x in value]
        return None


_BIGINT_PK = BigInteger().with_variant(Integer, "sqlite")


class CrawlSite(Base):
    """수집 대상 사이트 정책 (host + path_prefix 단위)."""

    __tablename__ = "crawl_sites"
    __table_args__ = (
        UniqueConstraint("host", "path_prefix", name="uq_crawl_sites_host_prefix"),
    )

    site_id: Mapped[str] = mapped_column(String(64), primary_key=True)
    site_name: Mapped[str] = mapped_column(String(120), nullable=False)
    host: Mapped[str] = mapped_column(String(120), nullable=False, index=True)
    path_prefix: Mapped[str] = mapped_column(String(160), nullable=False, default="")
    seed_url: Mapped[str] = mapped_column(String(512), nullable=False)
    category: Mapped[str] = mapped_column(String(32), nullable=False, default="family")
    tier: Mapped[int] = mapped_column(SmallInteger, nullable=False, default=2)
    crawl_interval_hours: Mapped[int] = mapped_column(Integer, nullable=False, default=168)
    max_pages: Mapped[int] = mapped_column(Integer, nullable=False, default=5000)
    allow_patterns: Mapped[List[str]] = mapped_column(JSON, nullable=False, default=list)
    deny_patterns: Mapped[List[str]] = mapped_column(JSON, nullable=False, default=list)
    enabled: Mapped[bool] = mapped_column(Boolean, nullable=False, default=True)
    approved: Mapped[bool] = mapped_column(Boolean, nullable=False, default=True)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False, default=_utcnow)
    updated_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False, default=_utcnow, onupdate=_utcnow)

    frontier_items: Mapped[List["CrawlFrontier"]] = relationship(
        back_populates="site", cascade="all, delete-orphan", passive_deletes=True
    )
    pages: Mapped[List["CrawlPage"]] = relationship(
        back_populates="site", cascade="all, delete-orphan", passive_deletes=True
    )
    rss_feeds: Mapped[List["CrawlRssFeed"]] = relationship(
        back_populates="site", cascade="all, delete-orphan", passive_deletes=True
    )


class CrawlRssFeed(Base):
    """공지 고속 레인(Fast Lane)이 주기적으로 폴링하는 K2Web RSS 피드 목록."""

    __tablename__ = "crawl_rss_feeds"
    __table_args__ = (
        Index("ix_crawl_rss_schedule", "enabled", "next_check_at"),
    )

    feed_url_hash: Mapped[str] = mapped_column(String(64), primary_key=True)
    feed_url: Mapped[str] = mapped_column(String(1024), unique=True, nullable=False)
    site_id: Mapped[str] = mapped_column(
        String(64), ForeignKey("crawl_sites.site_id", ondelete="CASCADE"), nullable=False, index=True
    )
    enabled: Mapped[bool] = mapped_column(Boolean, nullable=False, default=True)
    fail_count: Mapped[int] = mapped_column(SmallInteger, nullable=False, default=0)
    last_checked_at: Mapped[Optional[datetime]] = mapped_column(DateTime(timezone=True), nullable=True)
    next_check_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False, default=_utcnow)

    site: Mapped["CrawlSite"] = relationship(back_populates="rss_feeds")


class CrawlFrontier(Base):
    """수집 대기·완료 URL 큐(Frontier)."""

    __tablename__ = "crawl_frontier"
    __table_args__ = (
        Index("ix_crawl_frontier_schedule", "status", "next_crawl_at"),
        Index("ix_crawl_frontier_site_status", "site_id", "status"),
    )

    url_hash: Mapped[str] = mapped_column(String(64), primary_key=True)
    canonical_url: Mapped[str] = mapped_column(String(1024), unique=True, nullable=False)
    site_id: Mapped[str] = mapped_column(
        String(64), ForeignKey("crawl_sites.site_id", ondelete="CASCADE"), nullable=False, index=True
    )
    host: Mapped[str] = mapped_column(String(120), nullable=False, index=True)
    depth: Mapped[int] = mapped_column(SmallInteger, nullable=False, default=0)
    status: Mapped[str] = mapped_column(String(20), nullable=False, default="pending")  # pending | fetched | failed | blocked
    http_status: Mapped[Optional[int]] = mapped_column(SmallInteger, nullable=True)
    etag: Mapped[Optional[str]] = mapped_column(String(256), nullable=True)
    last_modified: Mapped[Optional[str]] = mapped_column(String(128), nullable=True)
    fail_count: Mapped[int] = mapped_column(SmallInteger, nullable=False, default=0)
    anchor_texts: Mapped[List[str]] = mapped_column(JSON, nullable=False, default=list)
    next_crawl_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False, default=_utcnow)
    last_crawled_at: Mapped[Optional[datetime]] = mapped_column(DateTime(timezone=True), nullable=True)

    site: Mapped["CrawlSite"] = relationship(back_populates="frontier_items")
    page: Mapped[Optional["CrawlPage"]] = relationship(
        back_populates="frontier_item", cascade="all, delete-orphan", passive_deletes=True, uselist=False
    )


class CrawlPage(Base):
    """정제된 웹페이지 본문과 메타데이터."""

    __tablename__ = "crawl_pages"
    __table_args__ = (
        Index("ix_crawl_pages_site_pub", "site_id", "published_at"),
    )

    id: Mapped[int] = mapped_column(_BIGINT_PK, primary_key=True, autoincrement=True)
    url_hash: Mapped[str] = mapped_column(
        String(64), ForeignKey("crawl_frontier.url_hash", ondelete="CASCADE"), unique=True, nullable=False
    )
    site_id: Mapped[str] = mapped_column(
        String(64), ForeignKey("crawl_sites.site_id", ondelete="CASCADE"), nullable=False, index=True
    )
    canonical_url: Mapped[str] = mapped_column(String(1024), nullable=False)
    host: Mapped[str] = mapped_column(String(120), nullable=False)
    title: Mapped[str] = mapped_column(Text, nullable=False, default="")
    headings: Mapped[str] = mapped_column(Text, nullable=False, default="")
    body_text: Mapped[str] = mapped_column(Text, nullable=False, default="")
    attachments: Mapped[List[Dict[str, str]]] = mapped_column(JSON, nullable=False, default=list)
    content_hash: Mapped[str] = mapped_column(String(64), nullable=False)
    published_at: Mapped[Optional[datetime]] = mapped_column(DateTime(timezone=True), nullable=True)
    crawled_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False, default=_utcnow)

    site: Mapped["CrawlSite"] = relationship(back_populates="pages")
    frontier_item: Mapped["CrawlFrontier"] = relationship(back_populates="page")
    chunks: Mapped[List["CrawlChunk"]] = relationship(
        back_populates="page", cascade="all, delete-orphan", passive_deletes=True
    )


class CrawlChunk(Base):
    """검색·임베딩 단위 청크."""

    __tablename__ = "crawl_chunks"
    __table_args__ = (
        UniqueConstraint("page_id", "chunk_index", name="uq_crawl_chunks_page_idx"),
    )

    id: Mapped[int] = mapped_column(_BIGINT_PK, primary_key=True, autoincrement=True)
    page_id: Mapped[int] = mapped_column(
        _BIGINT_PK, ForeignKey("crawl_pages.id", ondelete="CASCADE"), nullable=False, index=True
    )
    chunk_index: Mapped[int] = mapped_column(Integer, nullable=False)
    chunk_text: Mapped[str] = mapped_column(Text, nullable=False)
    embedding: Mapped[Optional[List[float]]] = mapped_column(HalfVecType(1024), nullable=True)

    page: Mapped["CrawlPage"] = relationship(back_populates="chunks")
