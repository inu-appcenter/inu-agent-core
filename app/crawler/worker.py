"""인천대학교 패밀리·학과 사이트 크롤러 워커 및 CLI 진입점.

사용법:
    python -m app.crawler.worker
    python -m app.crawler.worker --once --site-id dept_cse --max-pages 50
"""
from __future__ import annotations

import argparse
import asyncio
from datetime import datetime, timedelta, timezone
import signal
from typing import Any, Dict, List, Optional, Sequence
from urllib.parse import urlparse

import httpx
from sqlalchemy import func, select
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from app.agent.notice_search import parse_rss
from app.core.config import settings
from app.core.logging import logger, setup_logging
from app.crawler.embedder import CrawlerEmbedder, default_embedder
from app.crawler.extractor import extract_page
from app.crawler.fetcher import PoliteFetcher
from app.crawler.indexer import index_html_page
from app.crawler.rss_lane import RssFastLane, register_rss_feeds
from app.crawler.seeds import sync_seeds
from app.crawler.url_utils import (
    canonicalize_url,
    hash_url,
    is_globally_denied,
    is_inu_subdomain,
    make_discovered_site_id,
    match_site,
)
from app.db.base import close_db, get_sessionmaker, init_db
from app.db.crawl_models import CrawlFrontier, CrawlPage, CrawlSite
from app.tools.campus_web_fetch import validate_inu_url

MAX_FAIL_COUNT = 5
MAX_DEPTH = 4
MAX_ANCHOR_TEXTS = 10


def _utcnow() -> datetime:
    return datetime.now(timezone.utc)


def _merge_anchors(existing: Optional[List[str]], new_anchor: str) -> List[str]:
    merged = list(existing or [])
    cleaned = (new_anchor or "").strip()[:80]
    if cleaned and cleaned not in merged and len(merged) < MAX_ANCHOR_TEXTS:
        merged.append(cleaned)
    return merged


class CrawlerWorker:
    """crawl_frontier 배치 수집 → 본문 정제 → 변경 감지 → 청킹·임베딩 적재를 수행한다."""

    def __init__(
        self,
        sessionmaker: async_sessionmaker[AsyncSession],
        *,
        fetcher: Optional[PoliteFetcher] = None,
        embedder: Optional[CrawlerEmbedder] = None,
        batch_size: Optional[int] = None,
    ) -> None:
        self.sessionmaker = sessionmaker
        self.fetcher = fetcher or PoliteFetcher()
        self.embedder = embedder or default_embedder()
        self.rss_lane = RssFastLane(self.fetcher)
        self.batch_size = max(1, batch_size if batch_size is not None else settings.CRAWLER_BATCH_SIZE)
        self._stop_event = asyncio.Event()

    def request_stop(self) -> None:
        self._stop_event.set()

    async def bootstrap(self) -> int:
        """시드를 동기화하고 활성 사이트의 seed_url을 frontier에 등록한다."""
        async with self.sessionmaker() as session:
            added_sites = await sync_seeds(session)
            sites = (await session.execute(select(CrawlSite).where(CrawlSite.enabled.is_(True)))).scalars().all()
            existing_hashes = set((await session.execute(select(CrawlFrontier.url_hash))).scalars().all())
            now = _utcnow()
            added_urls = 0
            for site in sites:
                canon = canonicalize_url(site.seed_url)
                if not canon or is_globally_denied(canon):
                    continue
                uh = hash_url(canon)
                if uh in existing_hashes:
                    continue
                session.add(
                    CrawlFrontier(
                        url_hash=uh,
                        canonical_url=canon,
                        site_id=site.site_id,
                        host=site.host,
                        depth=0,
                        status="pending",
                        anchor_texts=[site.site_name],
                        next_crawl_at=now,
                    )
                )
                existing_hashes.add(uh)
                added_urls += 1
            if added_urls:
                await session.commit()
            logger.info(f"[CRAWLER] bootstrap complete: added_sites={added_sites}, added_seeds={added_urls}")
            return added_urls

    async def _load_due_batch(
        self,
        session: AsyncSession,
        *,
        site_id: Optional[str] = None,
        limit: Optional[int] = None,
    ) -> List[CrawlFrontier]:
        now = _utcnow()
        stmt = (
            select(CrawlFrontier)
            .where(CrawlFrontier.status.in_(("pending", "fetched")))
            .where(CrawlFrontier.next_crawl_at <= now)
            .order_by(CrawlFrontier.depth.asc(), CrawlFrontier.next_crawl_at.asc())
            .limit(limit or self.batch_size)
        )
        if site_id:
            stmt = stmt.where(CrawlFrontier.site_id == site_id)
        bind = session.get_bind()
        if bind is not None and bind.dialect.name == "postgresql":
            stmt = stmt.with_for_update(skip_locked=True)
        return list((await session.execute(stmt)).scalars().all())

    async def _record_discovered_host(self, session: AsyncSession, host: str, known_hosts: set[str]) -> None:
        if not host or host in known_hosts or not is_inu_subdomain(host):
            return
        if host in ("portal.inu.ac.kr", "erp.inu.ac.kr", "lms.inu.ac.kr", "mail.inu.ac.kr", "webmail.inu.ac.kr"):
            return
        site_id = make_discovered_site_id(host)
        existing = await session.get(CrawlSite, site_id)
        if existing is None:
            session.add(
                CrawlSite(
                    site_id=site_id,
                    site_name=host,
                    host=host,
                    path_prefix="",
                    seed_url=f"https://{host}/",
                    category="discovered",
                    tier=3,
                    crawl_interval_hours=168,
                    max_pages=1000,
                    enabled=False,
                    approved=False,
                )
            )
            logger.info(f"[CRAWLER] discovered new INU host: {host} (site_id={site_id})")
        known_hosts.add(host)

    async def _enqueue_links(
        self,
        session: AsyncSession,
        links: Sequence[tuple[str, str]],
        parent_depth: int,
        all_sites: Sequence[CrawlSite],
        site_counts: Dict[str, int],
        known_hosts: set[str],
    ) -> int:
        if parent_depth >= MAX_DEPTH or not links:
            return 0
        now = _utcnow()
        enqueued = 0
        for raw_url, anchor in links:
            canon = canonicalize_url(raw_url)
            if not canon or is_globally_denied(canon):
                continue
            ok, _ = validate_inu_url(canon)
            if not ok:
                continue
            host = (urlparse(canon).hostname or "").strip().lower()
            target_site = match_site(canon, all_sites, enabled_only=True)
            if target_site is None:
                await self._record_discovered_host(session, host, known_hosts)
                continue

            uh = hash_url(canon)
            existing = await session.get(CrawlFrontier, uh)
            if existing is not None:
                merged = _merge_anchors(existing.anchor_texts, anchor)
                if merged != existing.anchor_texts:
                    existing.anchor_texts = merged
                continue

            current_count = site_counts.get(target_site.site_id, 0)
            if current_count >= target_site.max_pages:
                continue
            session.add(
                CrawlFrontier(
                    url_hash=uh,
                    canonical_url=canon,
                    site_id=target_site.site_id,
                    host=host,
                    depth=parent_depth + 1,
                    status="pending",
                    anchor_texts=_merge_anchors([], anchor),
                    next_crawl_at=now,
                )
            )
            site_counts[target_site.site_id] = current_count + 1
            enqueued += 1
        return enqueued

    async def _ingest_rss(
        self,
        client: httpx.AsyncClient,
        session: AsyncSession,
        rss_urls: Sequence[str],
        parent_depth: int,
        all_sites: Sequence[CrawlSite],
        site_counts: Dict[str, int],
        known_hosts: set[str],
    ) -> int:
        discovered: List[tuple[str, str]] = []
        for rss_url in rss_urls:
            try:
                resp = await self.fetcher.fetch(client, rss_url, max_bytes=512_000)
                if resp.status_code != 200 or not resp.text:
                    continue
                for item in parse_rss(resp.text):
                    link = str(item.get("url") or "").strip()
                    title = str(item.get("title") or "").strip()
                    if link:
                        discovered.append((link, title))
            except Exception as exc:
                logger.debug(f"[CRAWLER] RSS fetch skipped ({rss_url}): {exc}")
        return await self._enqueue_links(session, discovered, parent_depth, all_sites, site_counts, known_hosts)

    async def process_batch(
        self,
        client: httpx.AsyncClient,
        *,
        site_id: Optional[str] = None,
        limit: Optional[int] = None,
    ) -> int:
        """대기 중인 frontier 배치 1회분을 수집·정제·임베딩·저장한다."""
        processed = 0
        async with self.sessionmaker() as session:
            batch = await self._load_due_batch(session, site_id=site_id, limit=limit)
            if not batch:
                return 0
            all_sites = list((await session.execute(select(CrawlSite))).scalars().all())
            site_map = {s.site_id: s for s in all_sites}
            known_hosts = {s.host.lower() for s in all_sites}
            count_rows = (
                await session.execute(select(CrawlFrontier.site_id, func.count(CrawlFrontier.url_hash)).group_by(CrawlFrontier.site_id))
            ).all()
            site_counts: Dict[str, int] = {row[0]: int(row[1]) for row in count_rows}
            new_notice_candidates: List[Any] = []
            campus_map_refresh_needed = False

            for item in batch:
                if self._stop_event.is_set():
                    break
                site = site_map.get(item.site_id)
                if site is None or not site.enabled:
                    item.status = "blocked"
                    continue
                interval = timedelta(hours=max(1, site.crawl_interval_hours))
                now = _utcnow()
                try:
                    resp = await self.fetcher.fetch(
                        client,
                        item.canonical_url,
                        etag=item.etag,
                        last_modified=item.last_modified,
                    )
                except Exception as exc:
                    item.fail_count += 1
                    item.last_crawled_at = now
                    backoff_hours = min(168, 2 ** min(item.fail_count, 7))
                    item.next_crawl_at = now + timedelta(hours=backoff_hours)
                    if item.fail_count >= MAX_FAIL_COUNT:
                        item.status = "failed"
                    logger.warning(f"[CRAWLER] fetch error ({item.canonical_url}): {exc}")
                    processed += 1
                    continue

                item.http_status = resp.status_code
                item.last_crawled_at = now

                if resp.not_modified:
                    item.status = "fetched"
                    item.etag = resp.etag
                    item.last_modified = resp.last_modified
                    item.fail_count = 0
                    item.next_crawl_at = now + interval
                    processed += 1
                    continue

                if resp.status_code in (401, 403):
                    item.status = "blocked"
                    item.next_crawl_at = now + timedelta(days=30)
                    processed += 1
                    continue

                if resp.status_code >= 400 or resp.status_code < 200:
                    item.fail_count += 1
                    if resp.status_code == 404 or item.fail_count >= MAX_FAIL_COUNT:
                        item.status = "failed"
                    item.next_crawl_at = now + timedelta(hours=min(168, 2 ** min(item.fail_count, 7)))
                    processed += 1
                    continue

                ctype = (resp.content_type or "").lower()
                if ctype and "html" not in ctype and "xml" not in ctype and "text" not in ctype:
                    item.status = "blocked"
                    item.next_crawl_at = now + timedelta(days=30)
                    processed += 1
                    continue

                extracted = extract_page(resp.text, resp.final_url or item.canonical_url)
                if extracted.is_login_wall or extracted.is_noise_page:
                    item.status = "blocked"
                    item.next_crawl_at = now + timedelta(days=30)
                    processed += 1
                    continue

                item.status = "fetched"
                item.etag = resp.etag
                item.last_modified = resp.last_modified
                item.fail_count = 0
                item.next_crawl_at = now + interval

                if extracted.redirect_url and len(extracted.body_text) < 80:
                    # K2Web 루트의 "site move" 같은 리다이렉트 스텁은 색인하지 않고 대상 URL을 depth=0(최우선)으로 올린다
                    await self._enqueue_links(
                        session,
                        [(extracted.redirect_url, site.site_name)],
                        -1 if item.depth == 0 else max(0, item.depth - 1),
                        all_sites,
                        site_counts,
                        known_hosts,
                    )
                    processed += 1
                    continue

                existed_before = (
                    await session.execute(select(CrawlPage.id).where(CrawlPage.url_hash == item.url_hash))
                ).scalar_one_or_none() is not None

                index_result = await index_html_page(
                    session,
                    site=site,
                    frontier_item=item,
                    extracted=extracted,
                    embedder=self.embedder,
                    now=now,
                )
                from app.crawler.campus_map_ingestor import is_official_campus_map_url

                if is_official_campus_map_url(item.canonical_url):
                    campus_map_refresh_needed = True

                if (not existed_before) or index_result.changed:
                    from app.crawler.k2web_registry import is_grad_or_ipsi_url, resolve_k2web_department
                    from app.proactive.crawler_bridge import is_proactive_candidate, is_result_notice_title
                    from app.proactive.notice_extractor import RawNotice

                    if is_proactive_candidate(item.canonical_url, extracted.title, extracted.published_at, now):
                        # 본문 + PII 명단이 아닌 첨부파일 텍스트 병합
                        att_parts: List[str] = []
                        for att in (extracted.attachments or [])[:3]:
                            fname = str(att.get("filename") or att.get("name") or "") if isinstance(att, dict) else ""
                            if "명단" in fname.replace(" ", ""):
                                continue
                            att_text = str(att.get("text") or "") if isinstance(att, dict) else ""
                            if att_text.strip():
                                att_parts.append(f"[첨부: {fname}]\n{att_text.strip()[:1200]}")
                        merged_body = (extracted.body_text or "")[:4000]
                        if att_parts:
                            merged_body = (merged_body + "\n\n" + "\n\n".join(att_parts))[:7000]
                        url_kind = is_grad_or_ipsi_url(item.canonical_url)
                        inferred_dept = (
                            site.site_name if site.category in ("dept", "department") else None
                        ) or resolve_k2web_department(item.canonical_url)
                        if site.category == "grad" or url_kind == "grad":
                            notice_source = "grad"
                        elif site.site_id == "family_ipsi" or url_kind == "ipsi":
                            notice_source = "family_ipsi"
                        else:
                            notice_source = site.category or site.site_id
                        notice_dept = None if notice_source in ("grad", "family_ipsi") else inferred_dept
                        new_notice_candidates.append(
                            RawNotice(
                                title=extracted.title[:300],
                                url=item.canonical_url[:600],
                                body=merged_body,
                                source=notice_source,
                                department=notice_dept,
                                content_hash=(extracted.content_hash or "")[:64],
                                is_result_notice=is_result_notice_title(extracted.title),
                            )
                        )

                await self._enqueue_links(session, extracted.links, item.depth, all_sites, site_counts, known_hosts)
                if extracted.rss_urls:
                    await register_rss_feeds(session, site.site_id, extracted.rss_urls, now=now)
                    await self._ingest_rss(
                        client, session, extracted.rss_urls, item.depth, all_sites, site_counts, known_hosts
                    )
                processed += 1

            await session.commit()

        if new_notice_candidates:
            from app.proactive.crawler_bridge import dispatch_crawled_notices

            await dispatch_crawled_notices(
                self.sessionmaker,
                new_notice_candidates,
                embedder=self.embedder,
            )

            try:
                from app.verify.subscription_dispatcher import ChangedPageEvent, dispatch_verify_subscriptions

                stream_events = [
                    ChangedPageEvent(
                        url=n.url,
                        title=n.title,
                        body_text=n.body,
                        content_hash=n.content_hash,
                    )
                    for n in new_notice_candidates
                ]
                await dispatch_verify_subscriptions(
                    self.sessionmaker,
                    stream_events,
                    embedder=self.embedder,
                )
            except Exception as exc:
                logger.debug(f"[VERIFY_STREAM] worker hook skipped ({type(exc).__name__})")

        if campus_map_refresh_needed:
            try:
                from app.crawler.campus_map_ingestor import ingest_official_campus_map

                await ingest_official_campus_map(
                    self.sessionmaker,
                    embedder=self.embedder,
                )
            except Exception as exc:
                logger.warning(f"[CAMPUS_MAP_INGEST] worker hook failed ({type(exc).__name__})")
        return processed

    async def run(
        self,
        *,
        once: bool = False,
        site_id: Optional[str] = None,
        max_pages: Optional[int] = None,
        rss_only: bool = False,
    ) -> int:
        await self.bootstrap()
        total = 0
        async with httpx.AsyncClient(timeout=httpx.Timeout(12.0), follow_redirects=False) as client:
            if rss_only:
                async with self.sessionmaker() as session:
                    res = await self.rss_lane.poll_due_feeds(client, session, site_id=site_id)
                logger.info(f"[CRAWLER] rss-only finished: {res}")
                return int(res.get("new_urls", 0))

            while not self._stop_event.is_set():
                async with self.sessionmaker() as session:
                    await self.rss_lane.poll_due_feeds(client, session, site_id=site_id)
                remaining = None if max_pages is None else max(0, max_pages - total)
                if remaining == 0:
                    break
                limit = self.batch_size if remaining is None else min(self.batch_size, remaining)
                count = await self.process_batch(client, site_id=site_id, limit=limit)
                total += count
                if once and (count == 0 or (max_pages is not None and total >= max_pages)):
                    break
                if count == 0:
                    await asyncio.sleep(settings.CRAWLER_IDLE_SLEEP_SEC)
        logger.info(f"[CRAWLER] worker stopped: total_processed={total}")
        return total


async def _amain(args: argparse.Namespace) -> None:
    setup_logging()
    ok = await init_db()
    if not ok:
        raise RuntimeError("DATABASE_URL이 설정되어 있어야 크롤러 워커를 실행할 수 있습니다.")
    sessionmaker = get_sessionmaker()
    if sessionmaker is None:
        raise RuntimeError("DB 세션 팩토리를 초기화하지 못했습니다.")

    worker = CrawlerWorker(sessionmaker)
    loop = asyncio.get_running_loop()
    for sig in (signal.SIGINT, signal.SIGTERM):
        try:
            loop.add_signal_handler(sig, worker.request_stop)
        except NotImplementedError:
            pass  # Windows event loop fallback

    try:
        await worker.run(once=args.once, site_id=args.site_id, max_pages=args.max_pages, rss_only=args.rss_only)
    finally:
        await close_db()


def main() -> None:
    parser = argparse.ArgumentParser(description="INU campus web crawler worker")
    parser.add_argument("--once", action="store_true", help="현재 대기 큐를 처리하고 종료")
    parser.add_argument("--rss-only", action="store_true", help="RSS 고속 레인만 1회 점검하고 종료")
    parser.add_argument("--site-id", type=str, default=None, help="특정 site_id만 수집")
    parser.add_argument("--max-pages", type=int, default=None, help="최대 처리 페이지 수")
    asyncio.run(_amain(parser.parse_args()))


if __name__ == "__main__":
    main()
