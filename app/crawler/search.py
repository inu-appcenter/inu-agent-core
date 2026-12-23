"""인천대학교 통합 검색 하이브리드 검색기 (pg_trgm + pgvector halfvec RRF)."""
from __future__ import annotations

from datetime import datetime, timezone
import re
from typing import Any, Dict, List, Optional, Tuple

import numpy as np
from sqlalchemy import select, text
from sqlalchemy.ext.asyncio import AsyncSession

from app.agent.campus_sites import _SHORT_NAMES, dept_site
from app.core.config import settings
from app.core.logging import logger
from app.crawler.embedder import CrawlerEmbedder, default_embedder
from app.db.crawl_models import CrawlChunk, CrawlPage, CrawlSite

CANDIDATE_K = 30
RRF_K = 60
RECENT_DAYS = 180
OLD_DAYS = 730
SNIPPET_CHARS = 500
_TOKEN_RE = re.compile(r"[가-힣a-zA-Z0-9]{2,}")


def _utcnow() -> datetime:
    return datetime.now(timezone.utc)


def _format_pg_vector(vec: List[float]) -> str:
    return "[" + ",".join(f"{float(x):.6f}" for x in vec) + "]"


async def _resolve_hint_site_ids(session: AsyncSession, site_hint: Optional[str]) -> List[str]:
    if not site_hint or not site_hint.strip():
        return []
    hint = site_hint.strip().lower()
    sites = (await session.execute(select(CrawlSite).where(CrawlSite.enabled.is_(True)))).scalars().all()
    matched: List[str] = []

    hint_url = dept_site(hint) or _SHORT_NAMES.get(hint) or _SHORT_NAMES.get(site_hint.strip())
    for site in sites:
        if hint in site.site_name.lower() or hint in site.site_id.lower() or hint in site.host.lower():
            matched.append(site.site_id)
        elif hint_url and site.host.lower() in hint_url.lower():
            matched.append(site.site_id)
    return list(dict.fromkeys(matched))


def _freshness_boost(published_at: Optional[datetime], now: datetime) -> float:
    if published_at is None:
        return 0.0
    pub = published_at if published_at.tzinfo is not None else published_at.replace(tzinfo=timezone.utc)
    age_days = (now - pub).days
    if age_days <= RECENT_DAYS:
        return 0.003
    if age_days >= OLD_DAYS:
        return -0.002
    return 0.0


def _merge_rrf(
    kw_rows: List[Dict[str, Any]],
    vec_rows: List[Dict[str, Any]],
    *,
    hint_site_ids: set[str],
    limit: int,
) -> List[Dict[str, Any]]:
    now = _utcnow()
    by_chunk: Dict[int, Dict[str, Any]] = {}
    scores: Dict[int, float] = {}

    for rank, row in enumerate(kw_rows, start=1):
        cid = int(row["chunk_id"])
        by_chunk[cid] = row
        scores[cid] = scores.get(cid, 0.0) + 1.0 / (RRF_K + rank)

    for rank, row in enumerate(vec_rows, start=1):
        cid = int(row["chunk_id"])
        by_chunk.setdefault(cid, row)
        scores[cid] = scores.get(cid, 0.0) + 1.0 / (RRF_K + rank)

    for cid, row in by_chunk.items():
        if hint_site_ids and row["site_id"] in hint_site_ids:
            scores[cid] *= 1.3
        scores[cid] += _freshness_boost(row.get("published_at"), now)

    ranked = sorted(scores.items(), key=lambda kv: -kv[1])

    # 같은 페이지는 최고 점수 청크 1개만 유지해 다양성을 확보한다.
    results: List[Dict[str, Any]] = []
    seen_pages: set[int] = set()
    for cid, score in ranked:
        row = by_chunk[cid]
        pid = int(row["page_id"])
        if pid in seen_pages:
            continue
        seen_pages.add(pid)
        pub = row.get("published_at")
        pub_str = pub.date().isoformat() if isinstance(pub, datetime) else None
        results.append({
            "site_id": row["site_id"],
            "site_name": row["site_name"],
            "title": row["title"],
            "url": row["url"],
            "snippet": str(row["chunk_text"] or "")[:SNIPPET_CHARS],
            "published_at": pub_str,
            "attachments": list(row.get("attachments") or [])[:5],
            "score": round(score, 5),
        })
        if len(results) >= limit:
            break
    return results


async def _search_postgres(
    session: AsyncSession,
    combined_query: str,
    query_vec: Optional[List[float]],
    hint_site_ids: List[str],
    limit: int,
) -> List[Dict[str, Any]]:
    dim = int(settings.CRAWLER_EMBEDDING_DIM)
    kw_sql = text(
        """
        SELECT c.id AS chunk_id, p.id AS page_id, p.site_id, s.site_name,
               p.title, p.canonical_url AS url, c.chunk_text, p.published_at, p.attachments,
               (similarity(p.title, :q) * 2.0 + similarity(c.chunk_text, :q)) AS kw_score
        FROM crawl_chunks c
        JOIN crawl_pages p ON p.id = c.page_id
        JOIN crawl_sites s ON s.site_id = p.site_id
        WHERE s.enabled = TRUE
          AND (p.title % :q OR c.chunk_text % :q OR p.title ILIKE :like_q OR c.chunk_text ILIKE :like_q)
        ORDER BY kw_score DESC
        LIMIT :k
        """
    )
    kw_res = await session.execute(kw_sql, {"q": combined_query, "like_q": f"%{combined_query}%", "k": CANDIDATE_K})
    kw_rows = [dict(r) for r in kw_res.mappings().all()]

    vec_rows: List[Dict[str, Any]] = []
    if query_vec:
        vec_sql = text(
            f"""
            SELECT c.id AS chunk_id, p.id AS page_id, p.site_id, s.site_name,
                   p.title, p.canonical_url AS url, c.chunk_text, p.published_at, p.attachments,
                   (c.embedding <=> CAST(:vec AS halfvec({dim}))) AS dist
            FROM crawl_chunks c
            JOIN crawl_pages p ON p.id = c.page_id
            JOIN crawl_sites s ON s.site_id = p.site_id
            WHERE s.enabled = TRUE AND c.embedding IS NOT NULL
            ORDER BY dist ASC
            LIMIT :k
            """
        )
        vec_res = await session.execute(vec_sql, {"vec": _format_pg_vector(query_vec), "k": CANDIDATE_K})
        vec_rows = [dict(r) for r in vec_res.mappings().all()]

    return _merge_rrf(kw_rows, vec_rows, hint_site_ids=set(hint_site_ids), limit=limit)


def _cosine_sim(a: np.ndarray, b: np.ndarray) -> float:
    denom = float(np.linalg.norm(a) * np.linalg.norm(b))
    if denom == 0.0:
        return 0.0
    return float(np.dot(a, b) / denom)


async def _search_sqlite(
    session: AsyncSession,
    combined_query: str,
    query_vec: Optional[List[float]],
    hint_site_ids: List[str],
    limit: int,
) -> List[Dict[str, Any]]:
    stmt = (
        select(
            CrawlChunk.id,
            CrawlPage.id,
            CrawlPage.site_id,
            CrawlSite.site_name,
            CrawlPage.title,
            CrawlPage.canonical_url,
            CrawlChunk.chunk_text,
            CrawlPage.published_at,
            CrawlPage.attachments,
            CrawlChunk.embedding,
        )
        .join(CrawlPage, CrawlPage.id == CrawlChunk.page_id)
        .join(CrawlSite, CrawlSite.site_id == CrawlPage.site_id)
        .where(CrawlSite.enabled.is_(True))
    )
    rows = (await session.execute(stmt)).all()
    tokens = [t.lower() for t in _TOKEN_RE.findall(combined_query)] or [combined_query.lower()]

    kw_scored: List[Tuple[float, Dict[str, Any]]] = []
    vec_scored: List[Tuple[float, Dict[str, Any]]] = []
    q_arr = np.asarray(query_vec, dtype=np.float32) if query_vec else None

    for cid, pid, sid, sname, title, url, ctext, pub, atts, emb in rows:
        item = {
            "chunk_id": cid,
            "page_id": pid,
            "site_id": sid,
            "site_name": sname,
            "title": title,
            "url": url,
            "chunk_text": ctext,
            "published_at": pub,
            "attachments": atts or [],
        }
        tl = (title or "").lower()
        cl = (ctext or "").lower()
        kw_score = sum((2.0 if tok in tl else 0.0) + (1.0 if tok in cl else 0.0) for tok in tokens)
        if kw_score > 0:
            kw_scored.append((kw_score, item))
        if q_arr is not None and isinstance(emb, list) and len(emb) == len(q_arr):
            sim = _cosine_sim(q_arr, np.asarray(emb, dtype=np.float32))
            if sim > 0:
                vec_scored.append((sim, item))

    kw_scored.sort(key=lambda x: -x[0])
    vec_scored.sort(key=lambda x: -x[0])
    kw_rows = [it for _, it in kw_scored[:CANDIDATE_K]]
    vec_rows = [it for _, it in vec_scored[:CANDIDATE_K]]
    return _merge_rrf(kw_rows, vec_rows, hint_site_ids=set(hint_site_ids), limit=limit)


async def hybrid_search(
    session: AsyncSession,
    queries: List[str],
    *,
    site_hint: Optional[str] = None,
    limit: int = 6,
    embedder: Optional[CrawlerEmbedder] = None,
) -> Dict[str, Any]:
    """키워드(pg_trgm) + 벡터(halfvec) RRF 하이브리드 검색을 수행한다. 임베딩 실패 시 키워드로 폴백한다."""
    cleaned_queries = [q.strip() for q in queries if q and q.strip()][:3]
    if not cleaned_queries:
        return {"count": 0, "results": [], "degraded_keyword_only": False}

    combined = " ".join(cleaned_queries)
    hint_site_ids = await _resolve_hint_site_ids(session, site_hint)
    degraded = False
    query_vec: Optional[List[float]] = None

    emb = embedder or default_embedder()
    try:
        vecs = await emb.embed([combined])
        if vecs and vecs[0]:
            query_vec = vecs[0]
    except Exception as exc:
        degraded = True
        logger.warning(f"[CAMPUS_SEARCH] embedding failed, falling back to keyword-only: {exc}")

    bind = session.get_bind()
    if bind is not None and bind.dialect.name == "postgresql":
        results = await _search_postgres(session, combined, query_vec, hint_site_ids, limit)
    else:
        results = await _search_sqlite(session, combined, query_vec, hint_site_ids, limit)

    return {
        "count": len(results),
        "queries": cleaned_queries,
        "site_hint": site_hint,
        "degraded_keyword_only": degraded,
        "results": results,
    }
