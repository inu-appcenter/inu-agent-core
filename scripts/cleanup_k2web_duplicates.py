"""K2Web 교차 호스트 중복 수집 데이터 및 제목·스코핑 오염 멱등 정화 스크립트.

사용법:
    python scripts/cleanup_k2web_duplicates.py --dry-run
    python scripts/cleanup_k2web_duplicates.py --apply
"""
from __future__ import annotations

import argparse
import asyncio
import json
import sys
from pathlib import Path
from typing import Any, Dict, List, Set
from urllib.parse import parse_qsl, urlparse

# 프로젝트 루트를 sys.path에 추가해 컨테이너/로컬 어디서든 동일하게 실행
_ROOT = Path(__file__).resolve().parent.parent
if str(_ROOT) not in sys.path:
    sys.path.insert(0, str(_ROOT))

from sqlalchemy import delete, select
from sqlalchemy.ext.asyncio import AsyncSession

from app.crawler.extractor import _PAGINATION_TITLE_RE, clean_notice_title
from app.crawler.k2web_registry import (
    extract_k2web_slug,
    is_grad_or_ipsi_url,
    is_k2web_slug_owned_by_host,
    resolve_canonical_k2web_host,
    resolve_k2web_department,
)
from app.crawler.url_utils import canonicalize_url
from app.db.base import close_db, get_sessionmaker, init_db
from app.db.crawl_models import CrawlFrontier, CrawlRssFeed
from app.db.models import AgentOpenLoop, NoticeStructuredCache
from app.proactive.composer import dedup_title_key
from app.proactive.notice_extractor import compute_notice_key

_GNUBOARD_DERIVED_KEYS = frozenset({"sst", "sod", "sop", "sfl", "stx"})


def _is_cross_host_k2web(url: str) -> bool:
    parsed = urlparse(url or "")
    host = (parsed.hostname or "").strip().lower().rstrip(".")
    if not (host == "inu.ac.kr" or host.endswith(".inu.ac.kr")):
        return False
    slug = extract_k2web_slug(parsed.path or "/")
    if not slug:
        return False
    return not is_k2web_slug_owned_by_host(slug, host)


def _is_canonical_k2web_host(url: str) -> bool:
    parsed = urlparse(url or "")
    host = (parsed.hostname or "").strip().lower().rstrip(".")
    slug = extract_k2web_slug(parsed.path or "/")
    if not slug:
        return True
    owner = resolve_canonical_k2web_host(slug)
    if not owner:
        return is_k2web_slug_owned_by_host(slug, host)
    return host == owner


def _is_gnuboard_derived_list(url: str) -> bool:
    parsed = urlparse(url or "")
    if not (parsed.path or "").lower().endswith("/bbs/board.php"):
        return False
    keys = {k.lower() for k, _ in parse_qsl(parsed.query, keep_blank_values=False)}
    if "wr_id" in keys:
        return False
    return bool(keys & _GNUBOARD_DERIVED_KEYS)


def _is_gnuboard_list_any(url: str) -> bool:
    parsed = urlparse(url or "")
    if not (parsed.path or "").lower().endswith("/bbs/board.php"):
        return False
    keys = {k.lower() for k, _ in parse_qsl(parsed.query, keep_blank_values=False)}
    return "wr_id" not in keys


async def cleanup_k2web_data(session: AsyncSession, *, apply: bool = False) -> Dict[str, Any]:
    stats: Dict[str, Any] = {
        "apply": apply,
        "rss_total": 0,
        "rss_deleted": 0,
        "frontier_total": 0,
        "frontier_deleted_cross_host": 0,
        "frontier_deleted_gnuboard_list": 0,
        "notices_total": 0,
        "notices_deleted_noise": 0,
        "notices_deleted_dup": 0,
        "notices_updated": 0,
        "open_loops_total": 0,
        "open_loops_deleted_dup": 0,
        "open_loops_updated": 0,
    }

    # 1) crawl_rss_feeds: 교차 호스트 RSS 삭제
    rss_rows = (await session.execute(select(CrawlRssFeed.feed_url_hash, CrawlRssFeed.feed_url))).all()
    stats["rss_total"] = len(rss_rows)
    rss_to_delete: List[str] = [h for h, url in rss_rows if _is_cross_host_k2web(url)]
    stats["rss_deleted"] = len(rss_to_delete)
    if apply and rss_to_delete:
        for i in range(0, len(rss_to_delete), 1000):
            batch = rss_to_delete[i : i + 1000]
            await session.execute(delete(CrawlRssFeed).where(CrawlRssFeed.feed_url_hash.in_(batch)))

    # 2) crawl_frontier: 교차 호스트 URL 및 그누보드 정렬 증식 목록 삭제 (CASCADE로 crawl_pages/chunks 정리)
    fr_rows = (await session.execute(select(CrawlFrontier.url_hash, CrawlFrontier.canonical_url))).all()
    stats["frontier_total"] = len(fr_rows)
    fr_to_delete: List[str] = []
    for uh, url in fr_rows:
        if _is_cross_host_k2web(url):
            stats["frontier_deleted_cross_host"] += 1
            fr_to_delete.append(uh)
        elif _is_gnuboard_derived_list(url):
            stats["frontier_deleted_gnuboard_list"] += 1
            fr_to_delete.append(uh)
    if apply and fr_to_delete:
        for i in range(0, len(fr_to_delete), 1000):
            batch = fr_to_delete[i : i + 1000]
            await session.execute(delete(CrawlFrontier).where(CrawlFrontier.url_hash.in_(batch)))

    # 3) notice_structured_cache: 목록 노이즈 삭제 + 제목·학과·대학원 보정 + k2bbs 중복 병합
    notice_rows = list((await session.execute(select(NoticeStructuredCache))).scalars().all())
    stats["notices_total"] = len(notice_rows)

    kept_by_logical_key: Dict[str, List[NoticeStructuredCache]] = {}
    notices_to_delete: Set[str] = set()
    for row in notice_rows:
        if _is_gnuboard_list_any(row.url) or _PAGINATION_TITLE_RE.search(row.title or ""):
            notices_to_delete.add(row.notice_key)
            stats["notices_deleted_noise"] += 1
            continue
        logical_key = compute_notice_key(row.url, row.title)
        kept_by_logical_key.setdefault(logical_key, []).append(row)

    for logical_key, group in kept_by_logical_key.items():
        if len(group) > 1:
            # 표준 소유 호스트 행, 그 다음 notice_key가 logical_key와 일치하는 행 우선 보존
            group.sort(
                key=lambda r: (
                    0 if _is_canonical_k2web_host(r.url) else 1,
                    0 if r.notice_key == logical_key else 1,
                    r.extracted_at.timestamp() if r.extracted_at else 0.0,
                )
            )
            winner = group[0]
            for dup in group[1:]:
                notices_to_delete.add(dup.notice_key)
                stats["notices_deleted_dup"] += 1
        else:
            winner = group[0]

        changed = False
        new_title = clean_notice_title(winner.title)[:300]
        if new_title and new_title != winner.title:
            winner.title = new_title
            changed = True

        new_url = (canonicalize_url(winner.url) if winner.url else None) or winner.url
        if new_url and new_url != winner.url:
            winner.url = new_url[:600]
            changed = True

        url_kind = is_grad_or_ipsi_url(winner.url)
        if url_kind == "grad" and winner.source != "grad":
            winner.source = "grad"
            changed = True
        elif url_kind == "ipsi" and winner.source != "family_ipsi":
            winner.source = "family_ipsi"
            changed = True

        if winner.source not in ("grad", "family_ipsi", "inu_main", "council"):
            url_dept = resolve_k2web_department(winner.url)
            if url_dept and not winner.target_departments:
                winner.target_departments = [url_dept[:60]]
                changed = True

        if changed:
            stats["notices_updated"] += 1

    if apply and notices_to_delete:
        del_list = list(notices_to_delete)
        for i in range(0, len(del_list), 500):
            batch = del_list[i : i + 500]
            await session.execute(delete(NoticeStructuredCache).where(NoticeStructuredCache.notice_key.in_(batch)))

    # 4) agent_open_loops: 제목·URL 정제 + 사용자별 동일 정규화 제목 중복 병합
    loop_rows = list(
        (await session.execute(select(AgentOpenLoop).order_by(AgentOpenLoop.id.asc()))).scalars().all()
    )
    stats["open_loops_total"] = len(loop_rows)

    loop_groups: Dict[tuple[str, str, str], List[AgentOpenLoop]] = {}
    loops_to_delete: List[int] = []
    for lp in loop_rows:
        tkey = dedup_title_key(lp.title)
        if not tkey:
            continue
        loop_groups.setdefault((lp.user_id, lp.status, tkey), []).append(lp)

    for _gkey, group in loop_groups.items():
        if len(group) > 1:
            group.sort(
                key=lambda x: (
                    0 if _is_canonical_k2web_host(x.source_url or "") else 1,
                    x.id,
                )
            )
            winner = group[0]
            for dup in group[1:]:
                loops_to_delete.append(dup.id)
                stats["open_loops_deleted_dup"] += 1
        else:
            winner = group[0]

        changed = False
        new_title = clean_notice_title(winner.title)[:200]
        if new_title and new_title != winner.title:
            winner.title = new_title
            changed = True
        if winner.source_url:
            new_url = canonicalize_url(winner.source_url) or winner.source_url
            if new_url != winner.source_url:
                winner.source_url = new_url[:600]
                changed = True
        if changed:
            stats["open_loops_updated"] += 1

    if apply and loops_to_delete:
        await session.execute(delete(AgentOpenLoop).where(AgentOpenLoop.id.in_(loops_to_delete)))

    if apply:
        await session.commit()
    else:
        await session.rollback()

    return stats


async def _main() -> None:
    parser = argparse.ArgumentParser(description="Clean K2Web cross-host duplicates and normalize notices/open_loops")
    mode = parser.add_mutually_exclusive_group()
    mode.add_argument("--dry-run", action="store_true", help="변경 사항 없이 통계만 출력")
    mode.add_argument("--apply", action="store_true", help="실제 DB에 정화 반영")
    args = parser.parse_args()

    ok = await init_db()
    if not ok:
        raise RuntimeError("DATABASE_URL이 설정되어 있지 않습니다.")
    sm = get_sessionmaker()
    if sm is None:
        raise RuntimeError("DB 세션 팩토리를 초기화하지 못했습니다.")

    try:
        async with sm() as session:
            stats = await cleanup_k2web_data(session, apply=bool(args.apply))
            print(json.dumps(stats, ensure_ascii=False, indent=2))
    finally:
        await close_db()


if __name__ == "__main__":
    asyncio.run(_main())
