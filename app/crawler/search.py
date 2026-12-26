"""인천대학교 통합 검색 하이브리드 검색기 (pg_trgm + pgvector halfvec RRF + 동의어 확장)."""
from __future__ import annotations

import asyncio
from datetime import datetime, timezone
import re
from typing import Any, Dict, List, Optional, Sequence, Tuple

import numpy as np
from sqlalchemy import select, text
from sqlalchemy.ext.asyncio import AsyncSession

from app.agent.campus_sites import _SHORT_NAMES, dept_site
from app.core.config import settings
from app.core.logging import logger
from app.crawler.embedder import CrawlerEmbedder, default_embedder
from app.crawler.extractor import strip_k2web_boilerplate
from app.crawler.reranker import CrawlerReranker, default_reranker
from app.crawler.synonyms import expand_query, infer_site_hint
from app.db.crawl_models import CrawlChunk, CrawlPage, CrawlSite

CANDIDATE_K = 30
RRF_K = 60
MAX_VECTOR_DISTANCE = 0.42
STRICT_VECTOR_ONLY_DISTANCE = 0.35
RERANK_STAGE1_VECTOR_DISTANCE = 0.48
RECENT_90_DAYS = 90
RECENT_180_DAYS = 180
RECENT_365_DAYS = 365
OLD_DAYS = 730
SNIPPET_BEFORE = 60
SNIPPET_AFTER = 200
_TOKEN_RE = re.compile(r"[가-힣a-zA-Z0-9]{2,}")
_META_HEADER_RE = re.compile(r"^\[[^\]]+\][^\n]*\n?")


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


def _freshness_boost(published_at: Optional[datetime], url: str, now: datetime) -> float:
    """inu-portal-server의 3단계 최신성 가중치(90/180/365일)를 RRF 스케일에 맞춰 반영한다."""
    if published_at is None:
        return 0.0
    pub = published_at if published_at.tzinfo is not None else published_at.replace(tzinfo=timezone.utc)
    age_days = (now - pub).days
    if age_days <= RECENT_90_DAYS:
        return 0.008
    if age_days <= RECENT_180_DAYS:
        return 0.005
    if age_days <= RECENT_365_DAYS:
        return 0.003
    if age_days > OLD_DAYS:
        return -0.006 if "artclview.do" in (url or "").lower() else -0.001
    return 0.0


def _title_boost(title: str, raw_query: str, terms: Sequence[str]) -> float:
    """제목에 검색어 구문이나 핵심 토큰이 그대로 들어가면 가산점을 준다."""
    tl = (title or "").lower()
    if not tl:
        return 0.0
    compact_title = tl.replace(" ", "")
    compact_q = (raw_query or "").lower().replace(" ", "")
    if compact_q and compact_q in compact_title:
        return 0.015
    hits = sum(1 for t in terms if t.lower() in compact_title)
    if hits == 0:
        return 0.0
    return min(0.012, hits * 0.004)


def _build_snippet(chunk_text: str, terms: Sequence[str]) -> str:
    """메타 헤더와 K2Web UI 노이즈를 걷어내고 검색어 주변 문맥을 발췌한다."""
    body = _META_HEADER_RE.sub("", chunk_text or "")
    body = strip_k2web_boilerplate(body).replace("\n", " ")
    body = re.sub(r"\s{2,}", " ", body).strip()
    if not body:
        return ""

    low = body.lower()
    match_pos = -1
    for term in terms:
        pos = low.find(term.lower())
        if pos >= 0:
            match_pos = pos
            break

    max_len = SNIPPET_BEFORE + SNIPPET_AFTER
    if match_pos < 0:
        return body[:max_len] + ("…" if len(body) > max_len else "")

    start = max(0, match_pos - SNIPPET_BEFORE)
    end = min(len(body), match_pos + SNIPPET_AFTER)
    snippet = body[start:end].strip()
    if start > 0:
        snippet = "…" + snippet
    if end < len(body):
        snippet = snippet + "…"
    return snippet


def _compile_boundary_patterns(terms: Sequence[str]) -> List[re.Pattern[str]]:
    """한글·영숫자 단어 중간에 끼어든 오매칭(예: 여학생→참여학생)을 거르기 위한 어절 시작 경계 정규식."""
    patterns: List[re.Pattern[str]] = []
    seen: set[str] = set()
    for term in terms:
        cleaned = (term or "").strip()
        key = cleaned.lower()
        if len(cleaned) < 2 or key in seen:
            continue
        seen.add(key)
        patterns.append(re.compile(r"(?<![가-힣a-zA-Z0-9])" + re.escape(cleaned), re.IGNORECASE))
    return patterns


def _filter_kw_rows(
    kw_rows: List[Dict[str, Any]],
    *,
    raw_tokens: Sequence[str],
    expanded_terms: Sequence[str],
) -> List[Dict[str, Any]]:
    """GIN ILIKE 후보에서 어절 시작 경계 매칭이 없는 오매칭 행을 제거하고 다중 토큰 일치 순으로 정렬한다."""
    raw_patterns = _compile_boundary_patterns(raw_tokens)
    exp_patterns = _compile_boundary_patterns(expanded_terms)
    if not raw_patterns and not exp_patterns:
        return kw_rows

    is_multi_token = len(raw_patterns) >= 2
    scored: List[Tuple[int, int, float, Dict[str, Any]]] = []
    for row in kw_rows:
        haystack = f"{row.get('title') or ''}\n{row.get('chunk_text') or ''}"
        raw_hits = sum(1 for pat in raw_patterns if pat.search(haystack))
        exp_hits = sum(1 for pat in exp_patterns if pat.search(haystack))
        if raw_hits == 0 and exp_hits == 0:
            continue
        if is_multi_token and raw_hits == 0 and exp_hits < 2:
            continue
        scored.append((raw_hits, exp_hits, float(row.get("kw_score") or 0.0), row))

    scored.sort(key=lambda item: (-item[0], -item[1], -item[2]))
    return [item[3] for item in scored]


def _filter_vec_rows(vec_rows: List[Dict[str, Any]], *, has_kw_hits: bool) -> List[Dict[str, Any]]:
    """거리 상한을 넘는 무관한 벡터 후보를 제거한다."""
    cutoff = MAX_VECTOR_DISTANCE if has_kw_hits else STRICT_VECTOR_ONLY_DISTANCE
    return [r for r in vec_rows if float(r.get("dist", 1.0)) <= cutoff]


def _merge_rrf(
    kw_rows: List[Dict[str, Any]],
    vec_rows: List[Dict[str, Any]],
    *,
    raw_query: str,
    terms: Sequence[str],
    hint_site_ids: set[str],
    limit: int,
    include_raw: bool = False,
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
        scores[cid] += _title_boost(str(row.get("title") or ""), raw_query, terms)
        scores[cid] += _freshness_boost(row.get("published_at"), str(row.get("url") or ""), now)

    ranked = sorted(scores.items(), key=lambda kv: -kv[1])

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
        item: Dict[str, Any] = {
            "site_id": row["site_id"],
            "site_name": row["site_name"],
            "title": row["title"],
            "url": row["url"],
            "snippet": _build_snippet(str(row["chunk_text"] or ""), terms),
            "published_at": pub_str,
            "attachments": list(row.get("attachments") or [])[:5],
            "score": round(score, 5),
        }
        if include_raw:
            item["_chunk_text"] = str(row["chunk_text"] or "")
            item["_published_dt"] = pub
        results.append(item)
        if len(results) >= limit:
            break
    return results


def _strip_internal_fields(items: List[Dict[str, Any]]) -> List[Dict[str, Any]]:
    return [{k: v for k, v in item.items() if not k.startswith("_")} for item in items]


async def _apply_reranker(
    reranker: CrawlerReranker,
    raw_query: str,
    candidates: List[Dict[str, Any]],
    *,
    hint_site_ids: set[str],
    limit: int,
) -> List[Dict[str, Any]]:
    """Cross-Encoder 리랭커로 1차 후보를 재채점해 정렬·0건 컷오프한다."""
    if not candidates:
        return []
    docs = [f"[{c['site_name']}] {c['title']}\n{c.get('_chunk_text', c['snippet'])}" for c in candidates]
    scores = await reranker.rerank(raw_query, docs)
    now = _utcnow()
    min_score = float(settings.CRAWLER_RERANKER_MIN_SCORE)
    compact_q = (raw_query or "").lower().replace(" ", "")

    reranked: List[Tuple[float, Dict[str, Any]]] = []
    for cand, rel_score in zip(candidates, scores):
        haystack_compact = f"{cand.get('title') or ''} {cand.get('_chunk_text') or ''}".lower().replace(" ", "")
        has_exact_phrase = bool(len(compact_q) >= 3 and compact_q in haystack_compact)
        if rel_score < min_score and not has_exact_phrase:
            continue
        final_score = float(rel_score)
        if hint_site_ids and cand["site_id"] in hint_site_ids:
            final_score += 0.08
        final_score += _freshness_boost(cand.get("_published_dt"), str(cand.get("url") or ""), now)
        out = {k: v for k, v in cand.items() if not k.startswith("_")}
        out["score"] = round(final_score, 5)
        reranked.append((final_score, out))

    reranked.sort(key=lambda pair: -pair[0])
    return [item for _, item in reranked[:limit]]


async def _run_postgres_kw(
    session: AsyncSession,
    raw_query: str,
    expanded_query: str,
    terms: Sequence[str],
) -> List[Dict[str, Any]]:
    like_patterns = [f"%{t}%" for t in terms[:6]] or [f"%{raw_query}%"]
    title_like_clauses = " OR ".join(f"p.title ILIKE :lk{i}" for i in range(len(like_patterns)))
    chunk_like_clauses = " OR ".join(f"c.chunk_text ILIKE :lk{i}" for i in range(len(like_patterns)))
    title_hits_expr = " + ".join(
        f"(CASE WHEN p.title ILIKE :lk{i} THEN 1 ELSE 0 END)" for i in range(len(like_patterns))
    )
    chunk_hits_expr = " + ".join(
        f"(CASE WHEN c.chunk_text ILIKE :lk{i} THEN 1 ELSE 0 END)" for i in range(len(like_patterns))
    )
    params: Dict[str, Any] = {
        "q": raw_query,
        "eq": expanded_query,
        "k": CANDIDATE_K,
        "body_k": CANDIDATE_K * 2,
    }
    for i, pat in enumerate(like_patterns):
        params[f"lk{i}"] = pat

    # p.title과 c.chunk_text를 단일 OR로 묶으면 GIN 인덱스를 타지 못하므로 CTE UNION ALL로 분리한다.
    kw_sql = text(
        f"""
        WITH title_hits AS (
            SELECT p.id AS page_id,
                   (GREATEST(similarity(p.title, :q), similarity(p.title, :eq)) * 5.0
                    + ({title_hits_expr}) * 2.0) AS kw_score
            FROM crawl_pages p
            JOIN crawl_sites s ON s.site_id = p.site_id
            WHERE s.enabled = TRUE
              AND (p.title % :q OR p.title % :eq OR {title_like_clauses})
            ORDER BY kw_score DESC
            LIMIT :k
        ),
        title_chunks AS (
            SELECT DISTINCT ON (c.page_id)
                   c.id AS chunk_id, c.page_id, th.kw_score
            FROM title_hits th
            JOIN crawl_chunks c ON c.page_id = th.page_id
            ORDER BY c.page_id, c.chunk_index ASC
        ),
        body_raw AS (
            SELECT c.id AS chunk_id, c.page_id,
                   ({chunk_hits_expr})::double precision AS kw_score
            FROM crawl_chunks c
            WHERE {chunk_like_clauses}
            ORDER BY kw_score DESC
            LIMIT :body_k
        ),
        body_chunks AS (
            SELECT br.chunk_id, br.page_id, br.kw_score
            FROM body_raw br
            JOIN crawl_pages p ON p.id = br.page_id
            JOIN crawl_sites s ON s.site_id = p.site_id
            WHERE s.enabled = TRUE
            ORDER BY br.kw_score DESC
            LIMIT :k
        ),
        combined AS (
            SELECT chunk_id, page_id, kw_score FROM title_chunks
            UNION ALL
            SELECT chunk_id, page_id, kw_score FROM body_chunks
        ),
        deduped AS (
            SELECT DISTINCT ON (chunk_id) chunk_id, page_id, kw_score
            FROM combined
            ORDER BY chunk_id, kw_score DESC
        )
        SELECT d.chunk_id, p.id AS page_id, p.site_id, s.site_name,
               p.title, p.canonical_url AS url, c.chunk_text, p.published_at, p.attachments,
               d.kw_score
        FROM deduped d
        JOIN crawl_chunks c ON c.id = d.chunk_id
        JOIN crawl_pages p ON p.id = d.page_id
        JOIN crawl_sites s ON s.site_id = p.site_id
        ORDER BY d.kw_score DESC
        LIMIT :k
        """
    )
    kw_res = await session.execute(kw_sql, params)
    return [dict(r) for r in kw_res.mappings().all()]


async def _run_postgres_vec(
    session: AsyncSession,
    query_vec: List[float],
) -> List[Dict[str, Any]]:
    dim = int(settings.CRAWLER_EMBEDDING_DIM)
    vec_sql = text(
        f"""
        WITH top_vec AS (
            SELECT c.id AS chunk_id, c.page_id, c.chunk_text,
                   (c.embedding <=> CAST(:vec AS halfvec({dim}))) AS dist
            FROM crawl_chunks c
            WHERE c.embedding IS NOT NULL
            ORDER BY c.embedding <=> CAST(:vec AS halfvec({dim}))
            LIMIT :vec_k
        )
        SELECT tv.chunk_id, p.id AS page_id, p.site_id, s.site_name,
               p.title, p.canonical_url AS url, tv.chunk_text, p.published_at, p.attachments,
               tv.dist
        FROM top_vec tv
        JOIN crawl_pages p ON p.id = tv.page_id
        JOIN crawl_sites s ON s.site_id = p.site_id
        WHERE s.enabled = TRUE
        ORDER BY tv.dist ASC
        LIMIT :k
        """
    )
    vec_res = await session.execute(
        vec_sql,
        {"vec": _format_pg_vector(query_vec), "k": CANDIDATE_K, "vec_k": CANDIDATE_K * 2},
    )
    return [dict(r) for r in vec_res.mappings().all()]


async def _search_postgres(
    session: AsyncSession,
    raw_query: str,
    expanded_query: str,
    terms: Sequence[str],
    query_vec: Optional[List[float]],
    hint_site_ids: List[str],
    limit: int,
) -> List[Dict[str, Any]]:
    kw_rows = await _run_postgres_kw(session, raw_query, expanded_query, terms)
    raw_tokens = _TOKEN_RE.findall(raw_query) or [raw_query]
    kw_rows = _filter_kw_rows(kw_rows, raw_tokens=raw_tokens, expanded_terms=terms)
    vec_rows = await _run_postgres_vec(session, query_vec) if query_vec else []
    vec_rows = _filter_vec_rows(vec_rows, has_kw_hits=bool(kw_rows))
    if not kw_rows and not vec_rows:
        return []
    return _merge_rrf(
        kw_rows,
        vec_rows,
        raw_query=raw_query,
        terms=terms,
        hint_site_ids=set(hint_site_ids),
        limit=limit,
    )


def _cosine_sim(a: np.ndarray, b: np.ndarray) -> float:
    denom = float(np.linalg.norm(a) * np.linalg.norm(b))
    if denom == 0.0:
        return 0.0
    return float(np.dot(a, b) / denom)


async def _search_sqlite(
    session: AsyncSession,
    raw_query: str,
    terms: Sequence[str],
    query_vec: Optional[List[float]],
    hint_site_ids: List[str],
    limit: int,
    *,
    reranker: Optional[CrawlerReranker] = None,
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
    raw_tokens = list(terms) or _TOKEN_RE.findall(raw_query) or [raw_query]
    raw_patterns = _compile_boundary_patterns(raw_tokens)
    tokens = [t.lower() for t in raw_tokens]

    kw_scored: List[Tuple[float, Dict[str, Any]]] = []
    vec_scored: List[Tuple[float, Dict[str, Any]]] = []
    q_arr = np.asarray(query_vec, dtype=np.float32) if query_vec else None
    max_vec_dist = RERANK_STAGE1_VECTOR_DISTANCE if reranker is not None else MAX_VECTOR_DISTANCE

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
        title_str = title or ""
        chunk_str = ctext or ""
        kw_score = sum(
            (5.0 if pat.search(title_str) else 0.0) + (1.0 if pat.search(chunk_str) else 0.0)
            for pat in raw_patterns
        )
        if kw_score > 0:
            item["kw_score"] = kw_score
            kw_scored.append((kw_score, item))
        if q_arr is not None and isinstance(emb, list) and len(emb) == len(q_arr):
            sim = _cosine_sim(q_arr, np.asarray(emb, dtype=np.float32))
            dist = 1.0 - sim
            if dist <= max_vec_dist:
                item["dist"] = dist
                vec_scored.append((dist, item))

    kw_scored.sort(key=lambda x: -x[0])
    vec_scored.sort(key=lambda x: x[0])
    kw_rows = _filter_kw_rows(
        [it for _, it in kw_scored[:CANDIDATE_K]],
        raw_tokens=raw_tokens,
        expanded_terms=tokens,
    )
    all_vec_rows = [it for _, it in vec_scored[:CANDIDATE_K]]
    hint_set = set(hint_site_ids)

    if reranker is not None:
        stage1 = _merge_rrf(
            kw_rows,
            all_vec_rows,
            raw_query=raw_query,
            terms=tokens,
            hint_site_ids=hint_set,
            limit=max(limit, int(settings.CRAWLER_RERANKER_TOP_N)),
            include_raw=True,
        )
        if stage1:
            try:
                return await _apply_reranker(
                    reranker, raw_query, stage1, hint_site_ids=hint_set, limit=limit
                )
            except Exception as exc:
                logger.warning(f"[CAMPUS_SEARCH] reranker failed, falling back to RRF: {exc}")

    vec_rows = _filter_vec_rows(all_vec_rows, has_kw_hits=bool(kw_rows))
    if not kw_rows and not vec_rows:
        return []
    return _merge_rrf(
        kw_rows,
        vec_rows,
        raw_query=raw_query,
        terms=tokens,
        hint_site_ids=hint_set,
        limit=limit,
    )


async def hybrid_search(
    session: AsyncSession,
    queries: List[str],
    *,
    site_hint: Optional[str] = None,
    limit: int = 6,
    embedder: Optional[CrawlerEmbedder] = None,
    reranker: Optional[CrawlerReranker] = None,
) -> Dict[str, Any]:
    """키워드(pg_trgm + 동의어/불용어 정제) + 벡터(halfvec) 1차 추출 후 Cross-Encoder 리랭킹을 수행한다."""
    cleaned_queries = [q.strip() for q in queries if q and q.strip()][:3]
    if not cleaned_queries:
        return {"count": 0, "results": [], "highlight_terms": [], "degraded_keyword_only": False}

    raw_combined = " ".join(cleaned_queries)
    expanded_query, highlight_terms = expand_query(raw_combined)
    effective_hint = (site_hint or "").strip() or infer_site_hint(raw_combined)
    hint_site_ids = await _resolve_hint_site_ids(session, effective_hint)
    hint_set = set(hint_site_ids)
    emb = embedder or default_embedder()

    async def _embed_safe() -> Tuple[Optional[List[float]], bool]:
        try:
            vecs = await emb.embed([expanded_query])
            if vecs and vecs[0]:
                return vecs[0], False
            return None, False
        except Exception as exc:
            logger.warning(f"[CAMPUS_SEARCH] embedding failed, falling back to keyword-only: {exc}")
            return None, True

    bind = session.get_bind()
    is_pg = bind is not None and bind.dialect.name == "postgresql"
    effective_reranker = reranker if reranker is not None else (
        default_reranker() if is_pg and settings.CRAWLER_RERANKER_ENABLED else None
    )

    if is_pg:
        # 임베딩 HTTP 호출과 키워드 SQL은 자원이 분리되어 있으므로 병렬 실행한다.
        (query_vec, degraded), kw_rows = await asyncio.gather(
            _embed_safe(),
            _run_postgres_kw(session, raw_combined, expanded_query, highlight_terms),
        )
        kw_rows = _filter_kw_rows(kw_rows, raw_tokens=highlight_terms, expanded_terms=highlight_terms)
        raw_vec_rows = await _run_postgres_vec(session, query_vec) if query_vec else []

        results: Optional[List[Dict[str, Any]]] = None
        reranker_used = False
        if effective_reranker is not None:
            stage1_vec = [r for r in raw_vec_rows if float(r.get("dist", 1.0)) <= RERANK_STAGE1_VECTOR_DISTANCE]
            stage1 = _merge_rrf(
                kw_rows,
                stage1_vec,
                raw_query=raw_combined,
                terms=highlight_terms,
                hint_site_ids=hint_set,
                limit=max(limit, int(settings.CRAWLER_RERANKER_TOP_N)),
                include_raw=True,
            )
            if stage1:
                try:
                    results = await _apply_reranker(
                        effective_reranker, raw_combined, stage1, hint_site_ids=hint_set, limit=limit
                    )
                    reranker_used = True
                except Exception as exc:
                    logger.warning(f"[CAMPUS_SEARCH] reranker failed, falling back to RRF: {exc}")

        if results is None:
            vec_rows = _filter_vec_rows(raw_vec_rows, has_kw_hits=bool(kw_rows))
            if not kw_rows and not vec_rows:
                results = []
            else:
                results = _merge_rrf(
                    kw_rows,
                    vec_rows,
                    raw_query=raw_combined,
                    terms=highlight_terms,
                    hint_site_ids=hint_set,
                    limit=limit,
                )
    else:
        query_vec, degraded = await _embed_safe()
        results = await _search_sqlite(
            session,
            raw_combined,
            highlight_terms,
            query_vec,
            hint_site_ids,
            limit,
            reranker=effective_reranker,
        )
        reranker_used = effective_reranker is not None

    return {
        "count": len(results),
        "queries": cleaned_queries,
        "site_hint": effective_hint,
        "highlight_terms": highlight_terms,
        "degraded_keyword_only": degraded,
        "reranker_used": reranker_used,
        "results": results,
    }
