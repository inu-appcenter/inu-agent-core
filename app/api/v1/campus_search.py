"""공개 인천대학교 통합 검색 API (/api/v1/campus-search)."""
from __future__ import annotations

import time
from typing import Any, Dict, List, Optional

from fastapi import APIRouter, Depends, Query
from sqlalchemy import func, select
from sqlalchemy.ext.asyncio import AsyncSession

from app.crawler.search import hybrid_search
from app.db.base import get_db_session
from app.db.crawl_models import CrawlPage, CrawlSite

router = APIRouter(prefix="/campus-search", tags=["Campus Search"])


@router.get("", summary="인천대학교 패밀리·학과 사이트 통합 검색")
async def search_campus(
    q: str = Query(default="", max_length=200, description="검색어"),
    site: Optional[str] = Query(default=None, max_length=80, description="학과·기관 필터 힌트"),
    limit: int = Query(default=10, ge=1, le=20, description="최대 결과 수"),
    session: AsyncSession = Depends(get_db_session),
) -> Dict[str, Any]:
    cleaned = q.strip()
    if not cleaned:
        return {
            "query": "",
            "site_hint": site,
            "highlight_terms": [],
            "count": 0,
            "took_ms": 0,
            "degraded_keyword_only": False,
            "results": [],
        }

    started = time.perf_counter()
    payload = await hybrid_search(
        session,
        [cleaned],
        site_hint=(site or "").strip() or None,
        limit=limit,
    )
    took_ms = int((time.perf_counter() - started) * 1000)

    return {
        "query": cleaned,
        "site_hint": payload.get("site_hint"),
        "highlight_terms": list(payload.get("highlight_terms") or []),
        "count": int(payload.get("count", 0)),
        "took_ms": took_ms,
        "degraded_keyword_only": bool(payload.get("degraded_keyword_only", False)),
        "results": list(payload.get("results") or []),
    }


@router.get("/sites", summary="색인된 인천대학교 사이트 필터 목록")
async def list_searchable_sites(
    session: AsyncSession = Depends(get_db_session),
) -> Dict[str, Any]:
    rows = (
        await session.execute(
            select(
                CrawlSite.site_id,
                CrawlSite.site_name,
                CrawlSite.category,
                func.count(CrawlPage.id).label("page_count"),
            )
            .join(CrawlPage, CrawlPage.site_id == CrawlSite.site_id)
            .where(CrawlSite.enabled.is_(True))
            .group_by(CrawlSite.site_id, CrawlSite.site_name, CrawlSite.category)
            .order_by(func.count(CrawlPage.id).desc())
            .limit(30)
        )
    ).all()

    sites: List[Dict[str, Any]] = [
        {
            "site_id": row[0],
            "site_name": row[1],
            "category": row[2],
            "pages": int(row[3]),
        }
        for row in rows
    ]
    return {"sites": sites}
