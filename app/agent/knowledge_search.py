"""
학칙·규정·학교 자료 근거 검색 (search_knowledge)

AI 서버의 생성 없는 검색 API(`POST /inuchat/retrieve`)를 불러 학칙·규정 조문, 공지와 첨부(표·PDF),
학교 안내 페이지, 운영자 등록 자료의 근거 조각을 받아 온다. 답은 에이전트가 이 근거로 직접 쓴다.
(예전 경로인 /inuchat/chat은 INUChat이 만든 답 문장을 돌려줘서 LLM이 두 번 돌고 출처가 빠졌다.)

`AI_SERVER_INTERNAL_API_KEY`가 비어 있으면 도구를 노출하지 않는다(기능 플래그).
401이나 서버 오류가 나면 예전 경로(InuAiKnowledgeTool, /inuchat/chat)로 한 번 돌아가고 `fallback: true`를 붙인다.
"""
import json
import logging
import re
from datetime import date
from typing import Any, Dict, List, Optional

import httpx

from app.agent.dates import annotate_dates, today_kst
from app.core.config import settings

logger = logging.getLogger(__name__)

SEARCH_KNOWLEDGE = "search_knowledge"

FETCH_TIMEOUT = 8.0
MAX_QUERIES = 3
DEFAULT_LIMIT = 8
MAX_LIMIT = 15
SOURCES = ("law", "notice", "static", "admin")

LAW_ADMIN_RULE_GUIDE = (
    "[학칙·실무 기준 판정 체크리스트]\n"
    "1. admin(학교 등록 실무 기준)이 일반 조문보다 우선하나, 더 최근 당해 학기 공지가 동일 제도를 명시적으로 개정한 경우 최신 공지를 우선합니다.\n"
    "2. 공지 유의사항·단서('단', '다만')·특별 신분 전용 제한이 본문 일반 허용보다 우선합니다(하위 세부 조건부 특례가 있으면 특례 우선).\n"
    "3. 목적 자체가 규정상 불가하면 일반 신청 수단으로도 불가로 판정합니다.\n"
    "4. 교육과정 표에서 지정 필수·선택 학점이 분리 규정된 경우 합산하고(단일 수치로 축소 금지), 총 졸업학점과 하위 영역 중복 합산 금지, 무단위 표 숫자는 제목 단위와 결합하며, 일반 학생 질의에 특수·계약 과정 수치를 섞지 마세요.\n"
    "5. 수치 계산·환산 질문은 산출 과정을 먼저 전개한 뒤 최종 수치 결론을 제시하세요.\n"
    "6. 근거 규정명과 조항 번호(예: 학칙 제OO조)를 본문에 정확히 인용하세요."
)
_CROSS_REF_RE = re.compile(r"(?:별표|시행세칙|제\s*\d+\s*조(?:의\s*\d+)?\s*(?:에\s*따|을\s*준용|규정에\s*의))")

SOURCE_LABELS = {
    "law": "학칙·규정",
    "notice": "공지",
    "attachment": "공지 첨부",
    "static": "학교 안내 페이지",
    "admin": "학교 등록 자료",
}

FAIL_NOTE = "search_notices나 browser_open으로 원문을 확인하세요"


def knowledge_search_enabled() -> bool:
    return bool((settings.AI_SERVER_INTERNAL_API_KEY or "").strip())


def _queries(args: Dict[str, Any]) -> List[str]:
    raw = args.get("queries")
    if raw is None:
        raw = args.get("query") or args.get("question")
    if isinstance(raw, str):
        raw = [raw]
    out: List[str] = []
    for q in raw or []:
        q = str(q or "").strip()
        if q and q not in out:
            out.append(q[:200])
    return out[:MAX_QUERIES]


def _limit(args: Dict[str, Any]) -> int:
    try:
        n = int(args.get("limit") or DEFAULT_LIMIT)
    except (TypeError, ValueError):
        n = DEFAULT_LIMIT
    return max(1, min(MAX_LIMIT, n))


def _sources(args: Dict[str, Any]) -> List[str]:
    raw = args.get("sources")
    if isinstance(raw, str):
        raw = [raw]
    picked = [s for s in (str(x).strip().lower() for x in raw or []) if s in SOURCES]
    # 학칙만 고르면 학교 안내 페이지(장학 지급기준표, 졸업요건 등 규정을 정리한 운영 기준)를 놓친다. 함께 찾는다.
    if "law" in picked and "static" not in picked:
        picked.append("static")
    return picked


def _parse_date(value: str) -> Optional[date]:
    try:
        return date.fromisoformat(str(value or "")[:10])
    except ValueError:
        return None


def _header(item: Dict[str, Any], dated: str) -> str:
    parts = [SOURCE_LABELS.get(item.get("source"), item.get("source") or "자료")]
    title = str(item.get("title") or "").strip()
    if title:
        parts.append(title)
    where = str(item.get("regulation") or item.get("file_name") or "").strip()
    if where and where != title:
        parts.append(where)
    if item.get("semester"):
        parts.append(str(item["semester"]))
    if dated:
        parts.append(dated)
    if item.get("expired"):
        parts.append("지난 학기 기준")
    if item.get("url"):
        parts.append(str(item["url"]))
    return f"[{item.get('id') or '?'}] " + " · ".join(parts)


_ARTICLE_RE = re.compile(r"제\d+조(?:의\d+)?(?:\([^)]*\))?")


def _citation(item: Dict[str, Any]) -> str:
    """답에 그대로 옮겨 쓸 출처 한 줄. 규정은 '규정 이름 제○조(제목) URL', 나머지는 '제목 URL'."""
    title = str(item.get("title") or "").strip()
    url = str(item.get("url") or "").strip()
    regulation = str(item.get("regulation") or "").strip()
    article = _ARTICLE_RE.search(title)
    if regulation and article:
        name = f"{regulation} {article.group(0)}"
    else:
        name = title or regulation or str(item.get("file_name") or "").strip()
    return " ".join(x for x in (name, url) if x)


def format_results(payload: Dict[str, Any], today: Optional[date] = None) -> Dict[str, Any]:
    today = today or today_kst()
    evidence = []
    for item in payload.get("results") or []:
        if not isinstance(item, dict):
            continue
        posted = _parse_date(item.get("date") or "")
        dated = annotate_dates(str(item.get("date") or ""), today) if item.get("date") else ""
        row: Dict[str, Any] = {
            "id": item.get("id"),
            "header": _header(item, dated),
            "source": item.get("source"),
            "title": item.get("title") or "",
        }
        if item.get("regulation"):
            row["regulation"] = item["regulation"]
        if item.get("file_name"):
            row["file_name"] = item["file_name"]
        if dated:
            row["date"] = dated
        if item.get("valid_until"):
            row["valid_until"] = annotate_dates(str(item["valid_until"]), today)
        if item.get("expired"):
            row["expired"] = True
        if item.get("url"):
            row["url"] = item["url"]
        row["cite"] = _citation(item)
        row["text"] = annotate_dates(str(item.get("text") or ""), today, posted)
        evidence.append(row)

    result: Dict[str, Any] = {"count": len(evidence), "results": evidence}
    if evidence:
        result["cite_note"] = (
            "답에 쓴 근거마다 cite 값을 그대로 출처로 옮겨 쓴다. "
            "조문 번호·규정 이름을 바꾸거나 합치지 말고, [K1], [K1, K4] 같은 내부 청크 태그는 답변에 쓰지 않는다."
        )
        if any(r.get("source") in {"law", "admin"} for r in evidence):
            result["rule_guide"] = LAW_ADMIN_RULE_GUIDE
        if any("…(생략)" in str(r.get("text") or "") or _CROSS_REF_RE.search(str(r.get("text") or "")) for r in evidence):
            result["followup_hint"] = (
                "일부 본문이 생략되었거나 다른 조문·별표를 참조하고 있습니다. "
                "누락된 기준이나 별표·참조 조항이 필요하면 해당 조항명·별표명으로 search_knowledge를 1회 더 호출해 확인하세요."
            )
    if any(r.get("expired") for r in evidence):
        result["expired_note"] = "expired: true인 근거는 지난 학기 기준이다. 쓰면 '지난 학기 기준'이라고 밝히고 이번 학기 공지(search_notices)로 확인한다."
    if not evidence:
        result["hint"] = ("맞는 근거가 없다. 동의어·짧은 말로 queries를 바꾸거나 search_notices로 공지를 찾는다. "
                          "결과가 없다는 것만으로 '규정이 없다'고 단정하지 않는다.")
    return result


class KnowledgeSearcher:
    def __init__(self, client: Optional[httpx.AsyncClient] = None,
                 base_url: Optional[str] = None, api_key: Optional[str] = None):
        self._client = client
        self.base_url = (base_url or settings.INUCHAT_BASE_URL).rstrip("/")
        self.api_key = api_key if api_key is not None else settings.AI_SERVER_INTERNAL_API_KEY

    async def _post(self, body: Dict[str, Any]) -> httpx.Response:
        url = f"{self.base_url}/inuchat/retrieve"
        headers = {"Authorization": f"Bearer {self.api_key}"}
        if self._client is not None:
            return await self._client.post(url, json=body, headers=headers, timeout=FETCH_TIMEOUT)
        async with httpx.AsyncClient(timeout=FETCH_TIMEOUT) as c:
            return await c.post(url, json=body, headers=headers)

    async def _fallback(
        self,
        queries: List[str],
        reason: str,
        context: Optional[Dict[str, Any]] = None,
    ) -> Dict[str, Any]:
        from app.tools.inuchat import InuAiKnowledgeTool

        logger.warning(f"[KNOWLEDGE] retrieve failed ({reason}); falling back to /inuchat/chat")
        try:
            res = await InuAiKnowledgeTool(base_url=self.base_url).execute(
                {"question": queries[0]},
                context=context,
            )
        except Exception as e:  # 예비 경로도 실패하면 오류로 돌려준다
            res = {"success": False, "error": type(e).__name__}
        if not res.get("success"):
            return {"error": f"학칙·규정 검색 실패 ({reason}, 예비 경로: {res.get('error')})",
                    "fallback": True, "note": FAIL_NOTE}
        data = res.get("data") or {}
        return {
            "fallback": True,
            "note": ("검색 API 대신 INUChat이 만든 답변 문장이다. 근거 조각이 아니므로 숫자·기간은 citations의 원문으로 확인하고, "
                     "확인하지 못한 값은 단정하지 않는다."),
            "answer": annotate_dates(str(data.get("rag_answer") or "")),
            "citations": data.get("citations") or [],
        }

    async def search(self, args: Dict[str, Any], context: Optional[Dict[str, Any]] = None) -> str:
        queries = [expand_query(q) for q in _queries(args or {})]
        if not queries:
            return json.dumps({"error": "queries에 찾을 질문을 1~3개 넣으세요."}, ensure_ascii=False)
        body: Dict[str, Any] = {"queries": queries, "limit": _limit(args), "include_expired": False}
        sources = _sources(args)
        if sources:
            body["sources"] = sources

        try:
            resp = await self._post(body)
        except httpx.TimeoutException:
            return json.dumps({"error": f"학칙·규정 검색 시간 초과({int(FETCH_TIMEOUT)}초)", "note": FAIL_NOTE},
                              ensure_ascii=False)
        except httpx.HTTPError as e:
            return json.dumps({"error": f"학칙·규정 검색 연결 실패 ({type(e).__name__})", "note": FAIL_NOTE},
                              ensure_ascii=False)

        if resp.status_code == 401 or resp.status_code >= 500:
            return json.dumps(
                await self._fallback(queries, f"HTTP {resp.status_code}", context=context),
                ensure_ascii=False,
            )
        if resp.status_code != 200:
            return json.dumps({"error": f"학칙·규정 검색 실패 (HTTP {resp.status_code})", "note": FAIL_NOTE},
                              ensure_ascii=False)
        try:
            payload = resp.json()
        except ValueError:
            return json.dumps({"error": "학칙·규정 검색 응답을 읽지 못했습니다.", "note": FAIL_NOTE}, ensure_ascii=False)
        return json.dumps({"queries": queries, **format_results(payload)}, ensure_ascii=False)


# 학생 말과 규정·안내 페이지 용어가 다른 경우. 질의 수는 서버가 3개로 막으므로 같은 질의 끝에 붙인다.
QUERY_SYNONYMS = (
    ("성적장학", "학업 우수 장학금 직전학기 이수학점 평점평균"),
    ("성적 장학", "학업 우수 장학금 직전학기 이수학점 평점평균"),
    ("학고", "학사경고"),
    ("복전", "복수전공"),
    ("부전", "부전공"),
    ("휴학 연장", "휴학연기"),
    ("휴학연장", "휴학연기"),
    ("조졸", "조기졸업"),
    ("3년만에 졸업", "조기졸업"),
    ("결석", "출석 수업시간 3분의 1"),
    ("최대 학점", "기준취득학점"),
    ("몇 학점까지", "기준취득학점"),
    ("1기숙사", "제1기숙사"),
    ("2기숙사", "제2기숙사"),
    ("3기숙사", "제3기숙사"),
    ("기숙사 고장", "생활원 시설 고장신고"),
    ("와이파이", "무선랜 Wi-Fi"),
)


def expand_query(query: str) -> str:
    extra = [syn for key, syn in QUERY_SYNONYMS if key in query and syn not in query]
    return " ".join([query, *dict.fromkeys(extra)]) if extra else query


async def search_knowledge(args: Dict[str, Any], context: Optional[Dict[str, Any]] = None) -> str:
    return await KnowledgeSearcher().search(args, context=context)


async def prefetch_knowledge(
    query: str,
    *,
    limit: Optional[int] = None,
    timeout: Optional[float] = None,
    context: Optional[Dict[str, Any]] = None,
) -> Optional[str]:
    """0단계 병렬 프리페치용 단건 지식 검색.

    지연 방지를 위해 `/inuchat/chat` 폴백은 호출하지 않고,
    실패·타임아웃·0건 시 예외 없이 None을 반환한다.
    """
    if not knowledge_search_enabled():
        return None
    cleaned = str(query or "").strip()[:200]
    if not cleaned:
        return None
    resolved_limit = max(1, min(MAX_LIMIT, int(limit if limit is not None else settings.KNOWLEDGE_PREFETCH_LIMIT)))
    resolved_timeout = float(timeout if timeout is not None else settings.KNOWLEDGE_PREFETCH_TIMEOUT)
    expanded = expand_query(cleaned)
    body: Dict[str, Any] = {"queries": [expanded], "limit": resolved_limit, "include_expired": False}
    url = f"{settings.INUCHAT_BASE_URL.rstrip('/')}/inuchat/retrieve"
    headers = {"Authorization": f"Bearer {settings.AI_SERVER_INTERNAL_API_KEY}"}
    try:
        async with httpx.AsyncClient(timeout=resolved_timeout) as client:
            resp = await client.post(url, json=body, headers=headers)
    except httpx.TimeoutException:
        logger.warning(f"[KNOWLEDGE_PREFETCH] timeout ({resolved_timeout}s) for query={cleaned[:60]}")
        return None
    except httpx.HTTPError as e:
        logger.warning(f"[KNOWLEDGE_PREFETCH] connection error ({type(e).__name__}) for query={cleaned[:60]}")
        return None
    if resp.status_code != 200:
        logger.warning(f"[KNOWLEDGE_PREFETCH] HTTP {resp.status_code} for query={cleaned[:60]}")
        return None
    try:
        payload = resp.json()
    except ValueError:
        return None
    formatted = format_results(payload)
    if not formatted.get("count"):
        return None
    return json.dumps({"queries": [expanded], "prefetched": True, **formatted}, ensure_ascii=False)


def search_knowledge_schema() -> Dict[str, Any]:
    return {"type": "function", "function": {
        "name": SEARCH_KNOWLEDGE,
        "description": (
            "인천대 학칙·학사 규정 조문, 졸업·휴학·복학·전과·복수전공·장학 기준, 생활원(기숙사) 규정·생활수칙·FAQ·공지, "
            "캠퍼스 생활·시설 FAQ, 공지 첨부 내용(표·PDF), 학교 안내 페이지에서 질문에 맞는 근거 조각을 찾아 줍니다. "
            "각 근거에는 출처 종류·제목·조문 또는 첨부 이름·날짜·URL이 붙어 나옵니다. "
            "규정·자격·기준·기숙사/캠퍼스 FAQ를 묻는 질문에 먼저 쓰세요. 최근 모집·신청 기간·마감은 search_notices로 찾으세요."
        ),
        "parameters": {"type": "object", "properties": {
            "queries": {"type": "array", "items": {"type": "string"},
                        "description": "찾을 질문 1~3개. 같은 뜻을 다르게 말한 문장이나 규정 용어(동의어)를 함께 넣으세요. "
                                       "예: [\"휴학 최대 기간\", \"일반휴학 연한 학칙\"]"},
            "sources": {"type": "array", "items": {"type": "string", "enum": list(SOURCES)},
                        "description": "찾을 자료 종류(생략하면 전체). law=학칙·규정, notice=공지와 첨부, static=학교 안내 페이지, admin=학교 등록 자료"},
            "limit": {"type": "integer", "description": f"돌려받을 근거 수(1~{MAX_LIMIT}, 기본 {DEFAULT_LIMIT})"},
        }, "required": ["queries"]},
    }}
