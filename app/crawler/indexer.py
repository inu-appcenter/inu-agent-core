"""단일 페이지 DB/청크/임베딩 적재기.

Slow Lane(CrawlerWorker)과 Piggyback(사용자 조회 자동 색인)이 동일한 색인 경로를 공유한다.
"""
from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime, timezone
from typing import List, Optional

from sqlalchemy import delete, select
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.logging import logger
from app.crawler.embedder import CrawlerEmbedder
from app.crawler.extractor import ExtractedPage, chunk_page
from app.db.crawl_models import CrawlChunk, CrawlFrontier, CrawlPage, CrawlSite


@dataclass(frozen=True)
class IndexResult:
    page_id: int
    changed: bool
    chunks_written: int
    embedded_count: int


def _utcnow() -> datetime:
    return datetime.now(timezone.utc)


async def index_html_page(
    session: AsyncSession,
    *,
    site: CrawlSite,
    frontier_item: CrawlFrontier,
    extracted: ExtractedPage,
    embedder: CrawlerEmbedder,
    now: Optional[datetime] = None,
) -> IndexResult:
    """정제된 HTML 페이지를 crawl_pages/crawl_chunks에 upsert한다.

    content_hash가 같으면 crawled_at만 갱신하고 청크 재생성과 임베딩 호출을 건너뛴다.
    """
    ts = now or _utcnow()
    page = (
        await session.execute(select(CrawlPage).where(CrawlPage.url_hash == frontier_item.url_hash))
    ).scalar_one_or_none()

    if page is not None and page.content_hash == extracted.content_hash:
        page.crawled_at = ts
        return IndexResult(page_id=page.id, changed=False, chunks_written=0, embedded_count=0)

    if page is None:
        page = CrawlPage(
            url_hash=frontier_item.url_hash,
            site_id=site.site_id,
            canonical_url=frontier_item.canonical_url,
            host=frontier_item.host,
            title=extracted.title,
            headings=extracted.headings,
            body_text=extracted.body_text,
            attachments=extracted.attachments,
            content_hash=extracted.content_hash,
            published_at=extracted.published_at,
            crawled_at=ts,
        )
        session.add(page)
        await session.flush()
    else:
        page.title = extracted.title
        page.headings = extracted.headings
        page.body_text = extracted.body_text
        page.attachments = extracted.attachments
        page.content_hash = extracted.content_hash
        page.published_at = extracted.published_at
        page.crawled_at = ts
        await session.execute(delete(CrawlChunk).where(CrawlChunk.page_id == page.id))

    chunks = chunk_page(
        site.site_name,
        extracted.title,
        extracted.headings,
        extracted.body_text,
        frontier_item.anchor_texts,
        extracted.attachments,
    )
    if not chunks:
        return IndexResult(page_id=page.id, changed=True, chunks_written=0, embedded_count=0)

    embedded_count = 0
    try:
        raw_vectors = await embedder.embed(chunks)
        embeddings: List[Optional[List[float]]] = list(raw_vectors)
        embedded_count = sum(1 for v in embeddings if v)
    except Exception as exc:
        logger.warning(f"[CRAWLER] embedding skipped for {frontier_item.canonical_url}: {exc}")
        embeddings = [None] * len(chunks)

    for idx, (chunk_text, vec) in enumerate(zip(chunks, embeddings)):
        session.add(
            CrawlChunk(
                page_id=page.id,
                chunk_index=idx,
                chunk_text=chunk_text,
                embedding=vec,
            )
        )

    return IndexResult(
        page_id=page.id,
        changed=True,
        chunks_written=len(chunks),
        embedded_count=embedded_count,
    )
