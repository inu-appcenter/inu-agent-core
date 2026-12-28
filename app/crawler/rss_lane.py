"""K2Web RSS 공지 고속 레인(Fast Lane).

전체 HTML을 다시 훑지 않고 등록된 RSS 피드만 주기적으로 확인해,
crawl_frontier에 없는 새 공지 URL만 depth=0(최우선)으로 큐에 올린다.
"""
from __future__ import annotations

from datetime import datetime, timedelta, timezone
from typing import Dict, List, Optional, Sequence
from urllib.parse import parse_qsl, urlencode, urlparse, urlunparse

import httpx
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.agent.notice_search import parse_rss
from app.core.config import settings
from app.core.logging import logger
from app.crawler.fetcher import PoliteFetcher
from app.crawler.k2web_registry import extract_k2web_slug, is_k2web_slug_owned_by_host
from app.crawler.url_utils import canonicalize_url, hash_url, is_globally_denied, match_site
from app.db.crawl_models import CrawlFrontier, CrawlRssFeed, CrawlSite
from app.tools.campus_web_fetch import validate_inu_url

RSS_FAST_ROWS = 30
RSS_MAX_FAILS = 10
RSS_MAX_BACKOFF_HOURS = 24
MAX_ANCHOR_TEXTS = 10


def _utcnow() -> datetime:
    return datetime.now(timezone.utc)


def _merge_anchor(existing: Optional[List[str]], new_anchor: str) -> List[str]:
    merged = list(existing or [])
    cleaned = (new_anchor or "").strip()[:80]
    if cleaned and cleaned not in merged and len(merged) < MAX_ANCHOR_TEXTS:
        merged.append(cleaned)
    return merged


def normalize_rss_url(raw_url: str) -> Optional[str]:
    """K2Web RSS URL을 표준 소유 호스트 + row=30 기준으로 정규화한다."""
    if not raw_url or not isinstance(raw_url, str):
        return None
    canon = canonicalize_url(raw_url.strip()) or raw_url.strip()
    parsed = urlparse(canon)
    scheme = parsed.scheme.lower()
    if scheme not in ("http", "https"):
        return None
    host = (parsed.hostname or "").strip().lower().rstrip(".")
    if not host or "rsslist.do" not in (parsed.path or "").lower():
        return None
    if host == "inu.ac.kr" or host.endswith(".inu.ac.kr"):
        slug = extract_k2web_slug(parsed.path)
        if slug and not is_k2web_slug_owned_by_host(slug, host):
            return None

    params = [(k, v) for k, v in parse_qsl(parsed.query, keep_blank_values=False) if k.lower() != "row"]
    params.append(("row", str(RSS_FAST_ROWS)))
    params.sort(key=lambda kv: (kv[0], kv[1]))
    return urlunparse((scheme, host, parsed.path, "", urlencode(params), ""))


async def register_rss_feeds(
    session: AsyncSession,
    site_id: str,
    rss_urls: Sequence[str],
    *,
    now: Optional[datetime] = None,
) -> int:
    """발견된 K2Web RSS 피드를 crawl_rss_feeds에 중복 없이 등록한다."""
    if not rss_urls:
        return 0
    ts = now or _utcnow()
    added = 0
    seen_hashes: set[str] = set()
    for raw_url in rss_urls:
        feed_url = normalize_rss_url(raw_url)
        if not feed_url:
            continue
        ok, _ = validate_inu_url(feed_url)
        if not ok:
            continue
        feed_hash = hash_url(feed_url)
        if feed_hash in seen_hashes:
            continue
        seen_hashes.add(feed_hash)
        if await session.get(CrawlRssFeed, feed_hash) is not None:
            continue
        session.add(
            CrawlRssFeed(
                feed_url_hash=feed_hash,
                feed_url=feed_url,
                site_id=site_id,
                enabled=True,
                fail_count=0,
                next_check_at=ts,
            )
        )
        added += 1
    return added


class RssFastLane:
    """등록된 RSS 피드 중 주기가 돌아온 피드를 폴링해 신규 공지 URL을 depth=0으로 큐에 넣는다."""

    def __init__(self, fetcher: PoliteFetcher, *, interval_minutes: Optional[int] = None) -> None:
        self.fetcher = fetcher
        self.interval_minutes = max(
            1,
            interval_minutes if interval_minutes is not None else settings.CRAWLER_RSS_INTERVAL_MINUTES,
        )

    async def _load_due_feeds(
        self,
        session: AsyncSession,
        *,
        site_id: Optional[str] = None,
        limit: int = 40,
        now: Optional[datetime] = None,
    ) -> List[CrawlRssFeed]:
        ts = now or _utcnow()
        stmt = (
            select(CrawlRssFeed)
            .where(CrawlRssFeed.enabled.is_(True))
            .where(CrawlRssFeed.next_check_at <= ts)
            .order_by(CrawlRssFeed.next_check_at.asc())
            .limit(limit)
        )
        if site_id:
            stmt = stmt.where(CrawlRssFeed.site_id == site_id)
        bind = session.get_bind()
        if bind is not None and bind.dialect.name == "postgresql":
            stmt = stmt.with_for_update(skip_locked=True)
        return list((await session.execute(stmt)).scalars().all())

    async def poll_due_feeds(
        self,
        client: httpx.AsyncClient,
        session: AsyncSession,
        *,
        site_id: Optional[str] = None,
        limit: int = 40,
    ) -> Dict[str, int]:
        now = _utcnow()
        feeds = await self._load_due_feeds(session, site_id=site_id, limit=limit, now=now)
        if not feeds:
            return {"feeds_checked": 0, "new_urls": 0}

        all_sites = list((await session.execute(select(CrawlSite).where(CrawlSite.enabled.is_(True)))).scalars().all())
        interval = timedelta(minutes=self.interval_minutes)
        feeds_checked = 0
        new_urls = 0

        for feed in feeds:
            ts = _utcnow()
            feeds_checked += 1
            try:
                resp = await self.fetcher.fetch(client, feed.feed_url, max_bytes=512_000)
            except Exception as exc:
                self._mark_failure(feed, ts)
                logger.warning(f"[CRAWLER:RSS] fetch error ({feed.feed_url}): {exc}")
                continue

            if resp.status_code != 200 or not resp.text:
                self._mark_failure(feed, ts)
                continue

            feed.fail_count = 0
            feed.last_checked_at = ts
            feed.next_check_at = ts + interval

            for item in parse_rss(resp.text):
                raw_link = str(item.get("url") or "").strip()
                title = str(item.get("title") or "").strip()
                canon = canonicalize_url(raw_link)
                if not canon or is_globally_denied(canon):
                    continue
                ok, _ = validate_inu_url(canon)
                if not ok:
                    continue
                target_site = match_site(canon, all_sites, enabled_only=True)
                if target_site is None:
                    continue

                uh = hash_url(canon)
                existing = await session.get(CrawlFrontier, uh)
                if existing is not None:
                    merged = _merge_anchor(existing.anchor_texts, title)
                    if merged != existing.anchor_texts:
                        existing.anchor_texts = merged
                    continue

                host = (urlparse(canon).hostname or "").strip().lower()
                session.add(
                    CrawlFrontier(
                        url_hash=uh,
                        canonical_url=canon,
                        site_id=target_site.site_id,
                        host=host,
                        depth=0,  # 새 공지 최우선 수집
                        status="pending",
                        anchor_texts=_merge_anchor([], title),
                        next_crawl_at=ts,
                    )
                )
                new_urls += 1

        await session.commit()
        if new_urls > 0:
            logger.info(f"[CRAWLER:RSS] polled {feeds_checked} feeds, queued {new_urls} new notice URLs")
        return {"feeds_checked": feeds_checked, "new_urls": new_urls}

    @staticmethod
    def _mark_failure(feed: CrawlRssFeed, now: datetime) -> None:
        feed.fail_count = int(feed.fail_count or 0) + 1
        feed.last_checked_at = now
        if feed.fail_count >= RSS_MAX_FAILS:
            feed.next_check_at = now + timedelta(hours=RSS_MAX_BACKOFF_HOURS)
            return
        backoff_hours = min(RSS_MAX_BACKOFF_HOURS, 2 ** min(feed.fail_count - 1, 4))
        feed.next_check_at = now + timedelta(hours=backoff_hours)
