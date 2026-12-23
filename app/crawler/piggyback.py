"""사용자 조회 기반 백그라운드 자동 색인 (Piggyback / Read-Through Indexing).

에이전트가 browser_open 또는 search_notices로 이미 내려받은 공개 HTML을
응답 대기 시간 없이 백그라운드에서 통합 검색 DB(crawl_pages/crawl_chunks)에 반영한다.
"""
from __future__ import annotations

import asyncio
from datetime import datetime, timedelta, timezone
import time
from typing import Dict, List, Optional, Set
from urllib.parse import urlparse

from sqlalchemy import select

from app.core.config import settings
from app.core.logging import logger
from app.crawler.embedder import CrawlerEmbedder, default_embedder
from app.crawler.extractor import extract_page
from app.crawler.indexer import index_html_page
from app.crawler.rss_lane import register_rss_feeds
from app.crawler.url_utils import canonicalize_url, hash_url, is_globally_denied, match_site
from app.db.base import get_sessionmaker, is_db_enabled
from app.db.crawl_models import CrawlFrontier, CrawlSite
from app.tools.campus_web_fetch import validate_inu_url

MIN_HTML_CHARS = 200
MIN_BODY_CHARS = 50
MAX_ANCHOR_TEXTS = 10


def _utcnow() -> datetime:
    return datetime.now(timezone.utc)


def _merge_anchor(existing: Optional[List[str]], new_anchor: str) -> List[str]:
    merged = list(existing or [])
    cleaned = (new_anchor or "").strip()[:80]
    if cleaned and cleaned not in merged and len(merged) < MAX_ANCHOR_TEXTS:
        merged.append(cleaned)
    return merged


class PiggybackIndexer:
    """동시성·중복·대기열 상한을 두고 조회된 HTML을 백그라운드로 색인한다."""

    def __init__(
        self,
        *,
        max_concurrency: int = 2,
        max_pending_tasks: int = 32,
        recent_ttl_sec: int = 600,
        embedder: Optional[CrawlerEmbedder] = None,
    ) -> None:
        self.max_concurrency = max(1, max_concurrency)
        self.max_pending_tasks = max(1, max_pending_tasks)
        self.recent_ttl_sec = max(0, recent_ttl_sec)
        self._embedder = embedder
        self._sem: Optional[asyncio.Semaphore] = None
        self._sem_loop: Optional[asyncio.AbstractEventLoop] = None
        self._tasks: Set[asyncio.Task[None]] = set()
        self._in_flight: Set[str] = set()
        self._recent: Dict[str, float] = {}

    def _get_semaphore(self) -> asyncio.Semaphore:
        loop = asyncio.get_running_loop()
        if self._sem is None or self._sem_loop is not loop:
            self._sem = asyncio.Semaphore(self.max_concurrency)
            self._sem_loop = loop
        return self._sem

    def _prune_recent(self, now_mono: float) -> None:
        if self.recent_ttl_sec <= 0 or len(self._recent) < 256:
            return
        cutoff = now_mono - self.recent_ttl_sec
        expired = [k for k, ts in self._recent.items() if ts < cutoff]
        for k in expired:
            self._recent.pop(k, None)

    def schedule_html(self, url: str, html: str, *, anchor_text: str = "") -> bool:
        """조건에 맞는 공개 HTML이면 백그라운드 색인 태스크를 예약하고 True를 반환한다."""
        if not settings.CAMPUS_SEARCH_PIGGYBACK_ENABLED or not is_db_enabled():
            return False
        if get_sessionmaker() is None:
            return False
        if not html or len(html) < MIN_HTML_CHARS:
            return False

        canon = canonicalize_url(url)
        if not canon or is_globally_denied(canon):
            return False
        ok, _ = validate_inu_url(canon)
        if not ok:
            return False

        url_hash = hash_url(canon)
        now_mono = time.monotonic()
        self._prune_recent(now_mono)
        if url_hash in self._in_flight:
            return False
        last_ts = self._recent.get(url_hash)
        if last_ts is not None and (now_mono - last_ts) < self.recent_ttl_sec:
            return False
        if len(self._tasks) >= self.max_pending_tasks:
            return False

        try:
            loop = asyncio.get_running_loop()
        except RuntimeError:
            return False

        self._in_flight.add(url_hash)
        self._recent[url_hash] = now_mono
        task = loop.create_task(
            self._index_once(canon, url_hash, html, anchor_text),
            name=f"piggyback-{url_hash[:8]}",
        )
        self._tasks.add(task)
        task.add_done_callback(lambda t: self._on_done(t, url_hash))
        return True

    def _on_done(self, task: asyncio.Task[None], url_hash: str) -> None:
        self._tasks.discard(task)
        self._in_flight.discard(url_hash)
        if task.cancelled():
            return
        exc = task.exception()
        if exc is not None:
            logger.warning(f"[PIGGYBACK] background index failed ({url_hash[:8]}): {exc}")

    async def _index_once(self, canonical_url: str, url_hash: str, html: str, anchor_text: str) -> None:
        sessionmaker = get_sessionmaker()
        if sessionmaker is None:
            return
        async with self._get_semaphore():
            async with sessionmaker() as session:
                sites = list(
                    (await session.execute(select(CrawlSite).where(CrawlSite.enabled.is_(True)))).scalars().all()
                )
                site = match_site(canonical_url, sites, enabled_only=True)
                if site is None:
                    return

                extracted = extract_page(html, canonical_url)
                if extracted.is_login_wall or len(extracted.body_text) < MIN_BODY_CHARS:
                    return

                now = _utcnow()
                interval = timedelta(hours=max(1, site.crawl_interval_hours))
                frontier = await session.get(CrawlFrontier, url_hash)
                if frontier is None:
                    host = (urlparse(canonical_url).hostname or "").strip().lower()
                    frontier = CrawlFrontier(
                        url_hash=url_hash,
                        canonical_url=canonical_url,
                        site_id=site.site_id,
                        host=host,
                        depth=0,
                        status="fetched",
                        http_status=200,
                        anchor_texts=_merge_anchor([], anchor_text or extracted.title),
                        next_crawl_at=now + interval,
                        last_crawled_at=now,
                    )
                    session.add(frontier)
                    await session.flush()
                else:
                    frontier.status = "fetched"
                    frontier.http_status = 200
                    frontier.fail_count = 0
                    frontier.anchor_texts = _merge_anchor(frontier.anchor_texts, anchor_text or extracted.title)
                    frontier.last_crawled_at = now
                    frontier.next_crawl_at = now + interval

                embedder = self._embedder or default_embedder()
                result = await index_html_page(
                    session,
                    site=site,
                    frontier_item=frontier,
                    extracted=extracted,
                    embedder=embedder,
                    now=now,
                )
                if extracted.rss_urls:
                    await register_rss_feeds(session, site.site_id, extracted.rss_urls, now=now)
                await session.commit()
                if result.changed:
                    logger.info(
                        f"[PIGGYBACK] indexed {canonical_url} (chunks={result.chunks_written}, embedded={result.embedded_count})"
                    )

    async def flush(self, timeout: float = 5.0) -> None:
        """현재 실행 중인 백그라운드 색인 태스크가 끝날 때까지 대기한다."""
        if not self._tasks:
            return
        pending = list(self._tasks)
        await asyncio.wait(pending, timeout=timeout)

    async def shutdown(self, timeout: float = 5.0) -> None:
        if not self._tasks:
            return
        pending = list(self._tasks)
        _, still_running = await asyncio.wait(pending, timeout=timeout)
        for task in still_running:
            task.cancel()
        if still_running:
            await asyncio.gather(*still_running, return_exceptions=True)


piggyback_indexer = PiggybackIndexer()
