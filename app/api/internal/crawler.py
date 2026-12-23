"""운영자용 크롤러 상태·승인·재수집 내부 API (/internal/crawler)."""
from __future__ import annotations

from datetime import datetime, timezone
import hmac
from typing import Any, Dict, List, Optional

from fastapi import APIRouter, Depends, Header, HTTPException
from pydantic import BaseModel, ConfigDict
from sqlalchemy import func, select, update
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.config import settings
from app.db.base import get_db_session
from app.db.crawl_models import CrawlChunk, CrawlFrontier, CrawlPage, CrawlRssFeed, CrawlSite

router = APIRouter(prefix="/internal/crawler", tags=["Internal"])


def _check_admin_key(x_admin_key: str = Header(default="", alias="X-Admin-Key")) -> None:
    expected = (settings.AGENT_ADMIN_API_KEY or "").strip()
    if not expected or not x_admin_key or not hmac.compare_digest(x_admin_key.encode(), expected.encode()):
        raise HTTPException(status_code=401, detail="unauthorized")


class ToggleSiteRequest(BaseModel):
    model_config = ConfigDict(extra="ignore")

    enabled: bool
    approved: Optional[bool] = None


@router.get("/stats", dependencies=[Depends(_check_admin_key)])
async def get_crawler_stats(session: AsyncSession = Depends(get_db_session)) -> Dict[str, Any]:
    sites = (await session.execute(select(CrawlSite).order_by(CrawlSite.category, CrawlSite.site_id))).scalars().all()

    page_rows = (
        await session.execute(
            select(CrawlPage.site_id, func.count(CrawlPage.id), func.max(CrawlPage.crawled_at)).group_by(CrawlPage.site_id)
        )
    ).all()
    page_counts = {r[0]: (int(r[1]), r[2]) for r in page_rows}

    chunk_rows = (
        await session.execute(
            select(CrawlPage.site_id, func.count(CrawlChunk.id))
            .join(CrawlChunk, CrawlChunk.page_id == CrawlPage.id)
            .group_by(CrawlPage.site_id)
        )
    ).all()
    chunk_counts = {r[0]: int(r[1]) for r in chunk_rows}

    frontier_rows = (
        await session.execute(
            select(CrawlFrontier.site_id, CrawlFrontier.status, func.count(CrawlFrontier.url_hash)).group_by(
                CrawlFrontier.site_id, CrawlFrontier.status
            )
        )
    ).all()
    frontier_stats: Dict[str, Dict[str, int]] = {}
    for sid, status, cnt in frontier_rows:
        frontier_stats.setdefault(sid, {})[status] = int(cnt)

    rss_rows = (
        await session.execute(
            select(CrawlRssFeed.site_id, func.count(CrawlRssFeed.feed_url_hash)).group_by(CrawlRssFeed.site_id)
        )
    ).all()
    rss_counts = {r[0]: int(r[1]) for r in rss_rows}

    site_items: List[Dict[str, Any]] = []
    for s in sites:
        p_cnt, last_crawled = page_counts.get(s.site_id, (0, None))
        f_stat = frontier_stats.get(s.site_id, {})
        site_items.append({
            "site_id": s.site_id,
            "site_name": s.site_name,
            "host": s.host,
            "path_prefix": s.path_prefix,
            "category": s.category,
            "tier": s.tier,
            "enabled": bool(s.enabled),
            "approved": bool(s.approved),
            "pages": p_cnt,
            "chunks": chunk_counts.get(s.site_id, 0),
            "frontier_pending": f_stat.get("pending", 0),
            "frontier_fetched": f_stat.get("fetched", 0),
            "frontier_failed": f_stat.get("failed", 0),
            "frontier_blocked": f_stat.get("blocked", 0),
            "rss_feeds": rss_counts.get(s.site_id, 0),
            "last_crawled_at": last_crawled.isoformat() if isinstance(last_crawled, datetime) else None,
        })

    return {
        "total_sites": len(site_items),
        "enabled_sites": sum(1 for item in site_items if item["enabled"]),
        "total_pages": sum(item["pages"] for item in site_items),
        "total_chunks": sum(item["chunks"] for item in site_items),
        "total_rss_feeds": sum(item["rss_feeds"] for item in site_items),
        "sites": site_items,
    }


@router.get("/discovered", dependencies=[Depends(_check_admin_key)])
async def get_discovered_hosts(session: AsyncSession = Depends(get_db_session)) -> Dict[str, Any]:
    rows = (
        await session.execute(
            select(CrawlSite).where(CrawlSite.approved.is_(False)).order_by(CrawlSite.created_at.desc())
        )
    ).scalars().all()
    items = [
        {
            "site_id": s.site_id,
            "host": s.host,
            "seed_url": s.seed_url,
            "enabled": bool(s.enabled),
            "approved": bool(s.approved),
            "created_at": s.created_at.isoformat() if isinstance(s.created_at, datetime) else None,
        }
        for s in rows
    ]
    return {"count": len(items), "hosts": items}


@router.post("/sites/{site_id}/toggle", dependencies=[Depends(_check_admin_key)])
async def toggle_site(
    site_id: str,
    body: ToggleSiteRequest,
    session: AsyncSession = Depends(get_db_session),
) -> Dict[str, Any]:
    site = await session.get(CrawlSite, site_id)
    if site is None:
        raise HTTPException(status_code=404, detail="site_not_found")
    site.enabled = body.enabled
    if body.approved is not None:
        site.approved = body.approved
    elif body.enabled and not site.approved:
        site.approved = True
    await session.commit()
    return {
        "site_id": site.site_id,
        "enabled": bool(site.enabled),
        "approved": bool(site.approved),
    }


@router.post("/sites/{site_id}/recrawl", dependencies=[Depends(_check_admin_key)])
async def schedule_recrawl(
    site_id: str,
    session: AsyncSession = Depends(get_db_session),
) -> Dict[str, Any]:
    site = await session.get(CrawlSite, site_id)
    if site is None:
        raise HTTPException(status_code=404, detail="site_not_found")
    now = datetime.now(timezone.utc)
    result = await session.execute(
        update(CrawlFrontier)
        .where(CrawlFrontier.site_id == site_id)
        .where(CrawlFrontier.status != "blocked")
        .values(status="pending", next_crawl_at=now, fail_count=0)
    )
    await session.commit()
    return {
        "site_id": site_id,
        "queued_count": int(result.rowcount or 0),
        "scheduled_at": now.isoformat(),
    }
