"""크롤러(crawler-worker) -> 선톡 엔진 브릿지 훅.

- 정적 안내 페이지, 설문/홍보 노이즈, 14일 이상 지난 과거 글은 LLM 호출 전에 입구 컷한다.
- 개별 공지 처리 실패는 격리 로깅해 크롤러 워커의 색인 루프를 절대 멈추지 않는다.
"""
from __future__ import annotations

import re
from datetime import datetime, timedelta, timezone
from typing import Dict, Optional, Sequence

from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from app.core.config import settings
from app.core.logging import logger
from app.crawler.extractor import _PAGINATION_TITLE_RE
from app.proactive.notice_extractor import LLMExtractFn, RawNotice, default_llm_extract
from app.proactive.nudge_guard import KST
from app.proactive.service import ingest_and_dispatch_notice

MAX_NOTICE_AGE_DAYS = 14

_POST_URL_MARKERS = (
    "artclview.do",
    "/bbs/",
    "/notice/",
    "/board/",
    "starinu.inu.ac.kr",
    "job.inu.ac.kr",
)
_LIST_URL_MARKERS = (
    "artcllist.do",
    "rsslist.do",
    "/list.do",
    "boardlist",
    "noticelist",
    "bbslist",
)
_K2_BBS_BOARD_ROOT_RE = re.compile(r"/bbs/[^/]+/\d+/?$")
_LIST_TITLE_EXACT = frozenset({
    "게시글 리스트",
    "게시물 리스트",
    "게시글 목록",
    "게시물 목록",
    "공지사항 목록",
    "목록",
    "리스트",
})
_NOISE_TITLE_KEYWORDS = (
    "설문",
    "만족도",
    "오시는 길",
    "학과 소개",
    "학과소개",
    "연혁",
    "faq",
    "자료실",
    "행사 후기",
    "포토갤러리",
)
_RESULT_TITLE_KEYWORDS = (
    "결과발표",
    "결과 발표",
    "선발결과",
    "선발 결과",
    "합격자 발표",
    "합격자발표",
)


def is_result_notice_title(title: str) -> bool:
    low_title = (title or "").strip().lower()
    return any(k in low_title for k in _RESULT_TITLE_KEYWORDS)


def _is_list_page_title(clean_title: str) -> bool:
    return clean_title.lower() in _LIST_TITLE_EXACT


def _is_list_page_url(low_url: str) -> bool:
    if any(marker in low_url for marker in _LIST_URL_MARKERS):
        return True
    if "/bbs/board.php" in low_url and "wr_id=" not in low_url:
        return True
    if "/bbs/" in low_url and "artclview.do" not in low_url:
        path = low_url.split("?", 1)[0].split("#", 1)[0]
        if _K2_BBS_BOARD_ROOT_RE.search(path):
            return True
    return False


def is_proactive_candidate(
    url: str,
    title: str,
    published_at: Optional[datetime],
    now: Optional[datetime] = None,
) -> bool:
    """크롤링된 신규 페이지가 선톡 엔진 분석 후보인지 가볍게 걸러낸다."""
    clean_title = (title or "").strip()
    if len(clean_title) < 4 or _is_list_page_title(clean_title):
        return False
    if _PAGINATION_TITLE_RE.search(clean_title):
        return False

    low_title = clean_title.lower()
    if any(k in low_title for k in _NOISE_TITLE_KEYWORDS):
        return False

    low_url = (url or "").strip().lower()
    if _is_list_page_url(low_url):
        return False
    if not any(marker in low_url for marker in _POST_URL_MARKERS):
        return False

    if published_at is not None:
        ref = (now or datetime.now(KST)).astimezone(timezone.utc)
        pub = published_at.astimezone(timezone.utc) if published_at.tzinfo else published_at.replace(tzinfo=KST).astimezone(timezone.utc)
        if pub < ref - timedelta(days=MAX_NOTICE_AGE_DAYS):
            return False

    return True


async def _default_knowledge_lookup(query: str) -> Optional[str]:
    """학칙 교차 조사를 수행한다. 검색 키가 없거나 실패해도 선톡을 막지 않는다."""
    try:
        from app.agent.knowledge_search import knowledge_search_enabled, search_knowledge

        if not knowledge_search_enabled():
            return None
        raw = await search_knowledge(query, top_k=1)
        if not raw:
            return None
        return str(raw)[:200]
    except Exception:
        return None


async def dispatch_crawled_notices(
    sessionmaker: async_sessionmaker[AsyncSession],
    candidates: Sequence[RawNotice],
    llm_fn: Optional[LLMExtractFn] = None,
    force_enabled: bool = False,
    embedder=None,
) -> Dict[str, int]:
    """크롤러 커밋 이후 신규·변경 게시글 후보들을 독립 세션으로 선톡 엔진에 전달한다."""
    if not candidates:
        return {"processed": 0, "sent": 0, "errors": 0, "skipped_disabled": 0}
    if not force_enabled and not settings.PROACTIVE_CRAWLER_HOOK_ENABLED:
        return {"processed": 0, "sent": 0, "errors": 0, "skipped_disabled": len(candidates)}

    used_llm = llm_fn if llm_fn is not None else default_llm_extract
    processed = 0
    sent = 0
    errors = 0
    for raw in candidates:
        try:
            async with sessionmaker() as session:
                res = await ingest_and_dispatch_notice(
                    session,
                    raw,
                    llm_fn=used_llm,
                    knowledge_fn=_default_knowledge_lookup,
                    embedder=embedder,
                )
                processed += 1
                sent += int(res.get("sent", 0))
        except Exception as exc:
            errors += 1
            logger.warning(f"[CRAWLER_HOOK] proactive dispatch failed url={raw.url} ({type(exc).__name__})")
    return {"processed": processed, "sent": sent, "errors": errors, "skipped_disabled": 0}
