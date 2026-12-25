"""crawl_pages 코퍼스 조회, 경로(쿼리 보존)+해시 중복 제거, 결합 해시 계산."""
from __future__ import annotations

import hashlib
from dataclasses import dataclass
from datetime import datetime, timezone
from typing import List, Optional, Sequence
from urllib.parse import parse_qsl, urlencode, urlparse

from sqlalchemy import or_, select
from sqlalchemy.ext.asyncio import AsyncSession

from app.db.crawl_models import CrawlPage
from app.verify.schemas import SourceSpec

_PREFERRED_HOST = "www.inu.ac.kr"


@dataclass(frozen=True)
class CorpusPage:
    id: int
    canonical_url: str
    path_key: str
    host: str
    title: str
    body_text: str
    content_hash: str
    crawled_at: Optional[datetime]


def _extract_path_key(url: str) -> str:
    """경로와 정렬된 쿼리 파라미터를 보존해 서로 다른 게시글(seq=1 vs seq=2)이 병합되지 않도록 한다."""
    parsed = urlparse(url or "")
    path = (parsed.path or "").strip().rstrip("/").lower()
    if parsed.query:
        query = urlencode(sorted(parse_qsl(parsed.query, keep_blank_values=False)))
        return f"{path}?{query}" if query else path
    return path or (url or "").strip().lower()


def _escape_like(value: str) -> str:
    return (value or "").replace("\\", "\\\\").replace("%", "\\%").replace("_", "\\_")


def _to_utc_ts(dt: Optional[datetime]) -> float:
    if dt is None:
        return 0.0
    if dt.tzinfo is None:
        return dt.replace(tzinfo=timezone.utc).timestamp()
    return dt.astimezone(timezone.utc).timestamp()


def deduplicate_pages(pages: Sequence[CrawlPage], max_pages: int = 5) -> List[CorpusPage]:
    """동일 path_key + content_hash 복제본을 하나로 합치고, www.inu.ac.kr 우선 → 최신 crawled_at 순으로 고른다."""
    grouped: dict[tuple[str, str], List[CrawlPage]] = {}
    for page in pages:
        path_key = _extract_path_key(page.canonical_url)
        raw_hash = (page.content_hash or "").strip()
        # 빈 content_hash인 서로 다른 페이지가 하나로 뭉치지 않도록 id로 구분한다.
        dedup_hash = raw_hash if raw_hash else f"__empty__:{page.id}"
        grouped.setdefault((path_key, dedup_hash), []).append(page)

    picked: List[CorpusPage] = []
    for (path_key, _), group in grouped.items():
        group_sorted = sorted(
            group,
            key=lambda p: (
                1 if (p.host or "").lower() == _PREFERRED_HOST else 0,
                _to_utc_ts(p.crawled_at),
                p.id or 0,
            ),
            reverse=True,
        )
        rep = group_sorted[0]
        picked.append(
            CorpusPage(
                id=rep.id,
                canonical_url=rep.canonical_url,
                path_key=path_key,
                host=rep.host,
                title=rep.title or "",
                body_text=rep.body_text or "",
                content_hash=(rep.content_hash or "").strip(),
                crawled_at=rep.crawled_at,
            )
        )

    picked.sort(key=lambda p: (_to_utc_ts(p.crawled_at), p.id), reverse=True)
    return picked[:max_pages]


def compute_combined_hash(pages: Sequence[CorpusPage]) -> str:
    """실제 LLM에 전달될 대표 페이지들의 (path_key, content_hash)를 정렬해 단일 SHA-256 해시를 계산한다."""
    tokens = sorted(f"{p.path_key}:{p.content_hash}" for p in pages)
    payload = "|".join(tokens).encode("utf-8")
    return hashlib.sha256(payload).hexdigest()


async def fetch_corpus_pages(session: AsyncSession, source: SourceSpec) -> List[CorpusPage]:
    """SourceSpec 조건으로 crawl_pages를 조회하고 중복 제거된 대표 페이지 목록을 반환한다."""
    if not source.pathPatterns and not source.siteIds and not source.keywords:
        return []

    stmt = select(CrawlPage)
    conditions = []
    if source.pathPatterns:
        conditions.append(or_(*[CrawlPage.canonical_url.like(pat) for pat in source.pathPatterns]))
    if source.siteIds:
        conditions.append(CrawlPage.site_id.in_(source.siteIds))
    if source.keywords:
        kw_conds = []
        for kw in source.keywords:
            cleaned = (kw or "").strip()
            if not cleaned:
                continue
            kw_like = f"%{_escape_like(cleaned)}%"
            kw_conds.append(CrawlPage.title.ilike(kw_like, escape="\\"))
            kw_conds.append(CrawlPage.body_text.ilike(kw_like, escape="\\"))
        if kw_conds:
            conditions.append(or_(*kw_conds))

    for cond in conditions:
        stmt = stmt.where(cond)

    fetch_limit = min(max(source.maxPages * 20, 60), 200)
    stmt = stmt.order_by(CrawlPage.crawled_at.desc(), CrawlPage.id.desc()).limit(fetch_limit)

    rows = (await session.execute(stmt)).scalars().all()
    return deduplicate_pages(rows, max_pages=source.maxPages)


async def fetch_corpus_pages_multi(session: AsyncSession, sources: Sequence[SourceSpec]) -> List[CorpusPage]:
    """여러 SourceSpec 그룹을 각각 독립 조회하고 (path_key, content_hash) 중복을 제거해 순서를 유지한다."""
    seen: set[tuple[str, str]] = set()
    merged: List[CorpusPage] = []
    for spec in sources:
        group_pages = await fetch_corpus_pages(session, spec)
        for page in group_pages:
            dedup_hash = page.content_hash if page.content_hash else f"__empty__:{page.id}"
            key = (page.path_key, dedup_hash)
            if key in seen:
                continue
            seen.add(key)
            merged.append(page)
    return merged
