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
    return [s for s in (str(x).strip().lower() for x in raw or []) if s in SOURCES]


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
        row["text"] = annotate_dates(str(item.get("text") or ""), today, posted)
        evidence.append(row)

    result: Dict[str, Any] = {"count": len(evidence), "results": evidence}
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

    async def _fallback(self, queries: List[str], reason: str) -> Dict[str, Any]:
        from app.tools.inuchat import InuAiKnowledgeTool

        logger.warning(f"[KNOWLEDGE] retrieve failed ({reason}); falling back to /inuchat/chat")
        try:
            res = await InuAiKnowledgeTool(base_url=self.base_url).execute({"question": queries[0]})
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

    async def search(self, args: Dict[str, Any]) -> str:
        queries = _queries(args or {})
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
            return json.dumps(await self._fallback(queries, f"HTTP {resp.status_code}"), ensure_ascii=False)
        if resp.status_code != 200:
            return json.dumps({"error": f"학칙·규정 검색 실패 (HTTP {resp.status_code})", "note": FAIL_NOTE},
                              ensure_ascii=False)
        try:
            payload = resp.json()
        except ValueError:
            return json.dumps({"error": "학칙·규정 검색 응답을 읽지 못했습니다.", "note": FAIL_NOTE}, ensure_ascii=False)
        return json.dumps({"queries": queries, **format_results(payload)}, ensure_ascii=False)


async def search_knowledge(args: Dict[str, Any]) -> str:
    return await KnowledgeSearcher().search(args)


def search_knowledge_schema() -> Dict[str, Any]:
    return {"type": "function", "function": {
        "name": SEARCH_KNOWLEDGE,
        "description": (
            "인천대 학칙·학사 규정 조문, 졸업·휴학·복학·전과·복수전공·장학 기준, 공지 첨부 내용(표·PDF), 학교 안내 페이지에서 "
            "질문에 맞는 근거 조각을 찾아 줍니다. 각 근거에는 출처 종류·제목·조문 또는 첨부 이름·날짜·URL이 붙어 나옵니다. "
            "규정·자격·기준을 묻는 질문에 먼저 쓰세요. 최근 모집·신청 기간·마감은 search_notices로 찾으세요."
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
