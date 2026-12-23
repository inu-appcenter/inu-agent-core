"""인천대학교 패밀리·학과 사이트 통합 검색 도구 (search_campus_web)."""
from __future__ import annotations

import json
from typing import Any, Dict, List, Optional

from app.agent.dates import annotate_dates
from app.core.config import settings
from app.core.logging import logger
from app.crawler.embedder import CrawlerEmbedder
from app.crawler.search import hybrid_search
from app.db.base import get_sessionmaker, init_db, is_db_enabled

SEARCH_CAMPUS_WEB = "search_campus_web"
MAX_QUERIES = 3
DEFAULT_LIMIT = 6
MAX_LIMIT = 10


def campus_search_enabled() -> bool:
    return bool(settings.CAMPUS_SEARCH_ENABLED and is_db_enabled())


def _normalize_queries(args: Dict[str, Any]) -> List[str]:
    raw = args.get("queries")
    if raw is None:
        raw = args.get("query") or args.get("question")
    if isinstance(raw, str):
        raw = [raw]
    out: List[str] = []
    for item in raw or []:
        q = str(item or "").strip()
        if q and q not in out:
            out.append(q[:200])
    return out[:MAX_QUERIES]


def _normalize_limit(args: Dict[str, Any]) -> int:
    try:
        n = int(args.get("limit") or DEFAULT_LIMIT)
    except (TypeError, ValueError):
        n = DEFAULT_LIMIT
    return max(1, min(MAX_LIMIT, n))


def search_campus_web_schema() -> Dict[str, Any]:
    return {
        "type": "function",
        "function": {
            "name": SEARCH_CAMPUS_WEB,
            "description": (
                "미리 색인해 둔 인천대학교 학과·학부 홈페이지(64곳), 일반대학원, 패밀리 사이트"
                "(생활원·국제교류과·정보전산원·교육혁신본부·현장실습지원센터·취업경력개발원·생협·그레이트북스센터 등)에서 "
                "안내 페이지와 공지 URL을 키워드+의미 하이브리드로 빠르게 찾습니다. "
                "학칙·본교 규정은 search_knowledge를, 최근 모집·신청 일정은 search_notices를 우선 쓰세요."
            ),
            "parameters": {
                "type": "object",
                "properties": {
                    "queries": {
                        "type": "array",
                        "items": {"type": "string"},
                        "description": "검색어 1~3개 (예: ['컴퓨터공학부 졸업요건', '컴공 졸업학점'])",
                    },
                    "site_hint": {
                        "type": "string",
                        "description": "특정 학과나 기관명 (선택, 예: '컴공', '생활원', '정보전산원')",
                    },
                    "limit": {
                        "type": "integer",
                        "description": "반환할 최대 문서 수 (기본 6, 최대 10)",
                    },
                },
                "required": ["queries"],
            },
        },
    }


async def search_campus_web(
    args: Dict[str, Any],
    *,
    embedder: Optional[CrawlerEmbedder] = None,
) -> str:
    queries = _normalize_queries(args)
    if not queries:
        return json.dumps({"count": 0, "results": [], "error": "검색어를 입력하세요."}, ensure_ascii=False)

    sessionmaker = get_sessionmaker()
    if sessionmaker is None:
        if is_db_enabled():
            await init_db()
            sessionmaker = get_sessionmaker()
    if sessionmaker is None:
        return json.dumps(
            {"count": 0, "results": [], "error": "통합 검색 DB가 준비되지 않았습니다."},
            ensure_ascii=False,
        )

    site_hint = str(args.get("site_hint") or "").strip() or None
    limit = _normalize_limit(args)

    try:
        async with sessionmaker() as session:
            payload = await hybrid_search(
                session,
                queries,
                site_hint=site_hint,
                limit=limit,
                embedder=embedder,
            )
    except Exception as exc:
        logger.exception("[CAMPUS_SEARCH] hybrid_search failed")
        return json.dumps(
            {"count": 0, "results": [], "error": f"통합 검색 실패 ({type(exc).__name__})"},
            ensure_ascii=False,
        )

    for item in payload.get("results") or []:
        if item.get("snippet"):
            item["snippet"] = annotate_dates(item["snippet"])

    if payload.get("count", 0) > 0:
        payload["hint"] = "핵심 세부 조건이나 첨부파일 원문이 필요하면 해당 url을 browser_open으로 확인하세요."
    else:
        payload["hint"] = "색인된 결과가 없습니다. 검색어를 바꾸거나 search_notices·browser_open으로 직접 확인하세요."
    return json.dumps(payload, ensure_ascii=False)
