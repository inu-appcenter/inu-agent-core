"""crawl_pages 코퍼스 조회, 경로(쿼리 보존)+해시 중복 제거, 결합 해시 계산."""
from __future__ import annotations

import hashlib
import math
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from typing import Any, Awaitable, Callable, List, Optional, Sequence
from urllib.parse import parse_qsl, urlencode, urlparse

from sqlalchemy import or_, select
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.logging import logger
from app.db.crawl_models import CrawlPage
from app.verify.schemas import SourceSpec

_PREFERRED_HOST = "www.inu.ac.kr"
SearchFn = Callable[..., Awaitable[dict[str, Any]]]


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
    published_at: Optional[datetime] = None
    source_role: str = "REFERENCE"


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


def deduplicate_pages(
    pages: Sequence[CrawlPage],
    max_pages: int = 5,
    *,
    source_role: str = "REFERENCE",
) -> List[CorpusPage]:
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
                published_at=getattr(rep, "published_at", None),
                source_role=source_role,
            )
        )

    picked.sort(key=lambda p: (_to_utc_ts(p.crawled_at), p.id), reverse=True)
    return picked[:max_pages]


def _is_within_max_age(page: CorpusPage, max_age_days: Optional[int], now: datetime) -> bool:
    if max_age_days is None:
        return True
    pub = page.published_at
    if pub is None:
        # 게시일이 없는 공지 상세글(artclView.do)은 오래된/날짜 불명 노이즈 방지를 위해 제외한다.
        # 상시 기준 페이지(subview.do 등)는 유지한다.
        return "artclview.do" not in (page.canonical_url or "").lower()
    pub_utc = pub if pub.tzinfo is not None else pub.replace(tzinfo=timezone.utc)
    age = now - pub_utc
    if age < timedelta(days=-1):
        return False
    return age <= timedelta(days=max_age_days)


def _parse_finite_score(value: Any) -> Optional[float]:
    if value is None or isinstance(value, bool):
        return None
    try:
        parsed = float(value)
    except (TypeError, ValueError):
        return None
    return parsed if math.isfinite(parsed) else None


def compute_combined_hash(pages: Sequence[CorpusPage]) -> str:
    """실제 LLM에 전달될 대표 페이지들의 (path_key, content_hash)를 정렬해 단일 SHA-256 해시를 계산한다."""
    tokens = sorted(f"{p.path_key}:{p.content_hash}" for p in pages)
    payload = "|".join(tokens).encode("utf-8")
    return hashlib.sha256(payload).hexdigest()


async def _fetch_search_corpus_pages(
    session: AsyncSession,
    source: SourceSpec,
    queries: Sequence[str],
    *,
    search_fn: Optional[SearchFn] = None,
) -> List[CorpusPage]:
    """SourceSpec.searchQueries를 질의별로 hybrid_search 실행하고 점수·최신성 필터를 거쳐 CrawlPage 원문을 조회한다."""
    if not queries:
        return []

    if search_fn is None:
        from app.crawler.search import hybrid_search

        search_fn = hybrid_search

    search_limit = (
        min(max(source.maxPages * 5, 10), 40)
        if source.maxAgeDays is not None
        else min(max(source.maxPages * 3, 6), 20)
    )
    min_score = source.minScore
    best_score_by_url: dict[str, float] = {}
    fallback_seen = False

    # 다중 질의를 하나로 이어 붙이지 않고 개별 실행해 terms 절단과 리랭커 희석을 방지한다.
    for q in queries:
        resp = await search_fn(
            session,
            [q],
            site_hint=source.siteHint,
            limit=search_limit,
        )
        if not isinstance(resp, dict):
            continue
        if resp.get("reranker_used") is False:
            fallback_seen = True
        raw_results = resp.get("results") or []
        for item in raw_results:
            if not isinstance(item, dict):
                continue
            url = (item.get("url") or "").strip()
            if not url:
                continue
            score = _parse_finite_score(item.get("score"))
            if min_score is not None:
                if score is None or score < min_score:
                    continue
            eff_score = score if score is not None else 0.0
            prev = best_score_by_url.get(url)
            if prev is None or eff_score > prev:
                best_score_by_url[url] = eff_score

    if fallback_seen and min_score is not None and not best_score_by_url:
        logger.warning(
            "[VERIFY] hybrid_search fell back to RRF without reranker; minScore=%.3f filtered out results",
            min_score,
        )

    if not best_score_by_url:
        return []

    ordered_urls = [u for u, _ in sorted(best_score_by_url.items(), key=lambda kv: -kv[1])]
    rows = (
        await session.execute(
            select(CrawlPage).where(CrawlPage.canonical_url.in_(ordered_urls))
        )
    ).scalars().all()
    if not rows:
        return []

    # (path_key, content_hash) 단위로 먼저 묶어 www.inu.ac.kr를 서브도메인보다 우선하고, 최고 검색 점수를 부여한다.
    grouped_rows: dict[tuple[str, str], List[CrawlPage]] = {}
    best_group_score: dict[tuple[str, str], float] = {}
    for row in rows:
        if row.canonical_url not in best_score_by_url:
            continue
        path_key = _extract_path_key(row.canonical_url)
        raw_hash = (row.content_hash or "").strip()
        dedup_hash = raw_hash if raw_hash else f"__empty__:{row.id}"
        key = (path_key, dedup_hash)
        grouped_rows.setdefault(key, []).append(row)
        row_score = best_score_by_url.get(row.canonical_url, 0.0)
        prev = best_group_score.get(key)
        if prev is None or row_score > prev:
            best_group_score[key] = row_score

    now = datetime.now(timezone.utc)
    picked: List[tuple[float, CorpusPage]] = []
    for key, group in grouped_rows.items():
        candidates = deduplicate_pages(group, max_pages=1, source_role="SEARCH")
        if not candidates:
            continue
        page = candidates[0]
        if not _is_within_max_age(page, source.maxAgeDays, now):
            continue
        picked.append((best_group_score.get(key, 0.0), page))

    picked.sort(key=lambda pair: (-pair[0], -_to_utc_ts(pair[1].crawled_at), -pair[1].id))
    return [page for _, page in picked[: source.maxPages]]


async def fetch_corpus_pages(
    session: AsyncSession,
    source: SourceSpec,
    *,
    search_fn: Optional[SearchFn] = None,
) -> List[CorpusPage]:
    """SourceSpec 조건으로 crawl_pages를 조회하고 중복 제거된 대표 페이지 목록을 반환한다."""
    cleaned_queries = [q.strip() for q in source.searchQueries if q and q.strip()]
    if cleaned_queries:
        return await _fetch_search_corpus_pages(session, source, cleaned_queries, search_fn=search_fn)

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
    pages = deduplicate_pages(rows, max_pages=fetch_limit, source_role="REFERENCE")
    if source.maxAgeDays is not None:
        now = datetime.now(timezone.utc)
        pages = [p for p in pages if _is_within_max_age(p, source.maxAgeDays, now)]
    return pages[: source.maxPages]


async def fetch_corpus_pages_multi(
    session: AsyncSession,
    sources: Sequence[SourceSpec],
    *,
    search_fn: Optional[SearchFn] = None,
) -> List[CorpusPage]:
    """여러 SourceSpec 그룹을 각각 독립 조회하고 (path_key, content_hash) 중복을 제거해 순서를 유지한다."""
    seen: set[tuple[str, str]] = set()
    merged: List[CorpusPage] = []
    for spec in sources:
        group_pages = (
            await fetch_corpus_pages(session, spec, search_fn=search_fn)
            if search_fn is not None
            else await fetch_corpus_pages(session, spec)
        )
        for page in group_pages:
            dedup_hash = page.content_hash if page.content_hash else f"__empty__:{page.id}"
            key = (page.path_key, dedup_hash)
            if key in seen:
                continue
            seen.add(key)
            merged.append(page)
    return merged
