"""search_knowledge 도구: AI 서버 /inuchat/retrieve 근거 검색 (httpx.MockTransport로 확인)"""
import json
from datetime import date

import httpx
import pytest

from app.agent import knowledge_search as ks
from app.agent.knowledge_search import KnowledgeSearcher, search_knowledge_schema

BASE = "http://ai.test"
KEY = "test-internal-key"

SAMPLE = {
    "results": [
        {"id": "K1", "source": "law", "title": "인천대학교 학칙", "regulation": "제25조(휴학)",
         "file_name": "", "date": "2026-03-01", "semester": "", "valid_until": "", "expired": False,
         "url": "https://www.inu.ac.kr/inu/1560/subview.do", "score": 0.91,
         "text": "일반휴학은 통산 3년(6학기)을 초과할 수 없다."},
        {"id": "K2", "source": "attachment", "title": "2026-2학기 휴학 신청 안내", "regulation": "",
         "file_name": "휴학안내.pdf", "date": "2026-08-03", "semester": "2026-2", "valid_until": "2026-08-31",
         "expired": True, "url": "https://www.inu.ac.kr/bbs/inu/246/1/artclView.do", "score": 0.8,
         "text": "신청 기간 8/18~8/29"},
    ],
    "took_ms": 120,
    "runtime_scope": "prod",
}


def make_searcher(handler, api_key=KEY):
    client = httpx.AsyncClient(transport=httpx.MockTransport(handler))
    return KnowledgeSearcher(client=client, base_url=BASE, api_key=api_key)


@pytest.fixture(autouse=True)
def fixed_today(monkeypatch):
    monkeypatch.setattr(ks, "today_kst", lambda: date(2026, 12, 12))


@pytest.mark.asyncio
async def test_success_formats_evidence_with_headers_weekdays_and_urls():
    seen = {}

    def handler(request: httpx.Request) -> httpx.Response:
        seen["url"] = str(request.url)
        seen["auth"] = request.headers.get("authorization")
        seen["body"] = json.loads(request.content)
        return httpx.Response(200, json=SAMPLE)

    raw = await make_searcher(handler).search({"queries": ["휴학 최대 기간", "일반휴학 연한", "휴학 학칙", "넷째"],
                                                "sources": ["law", "bogus"], "limit": 99})
    out = json.loads(raw)

    assert seen["url"] == f"{BASE}/inuchat/retrieve"
    assert seen["auth"] == f"Bearer {KEY}"
    assert seen["body"] == {"queries": ["휴학 최대 기간", "일반휴학 연한", "휴학 학칙"], "limit": 15,
                            "include_expired": False, "sources": ["law", "static"]}

    assert out["count"] == 2
    k1, k2 = out["results"]
    assert k1["id"] == "K1"
    assert k1["header"].startswith("[K1] 학칙·규정 · 인천대학교 학칙 · 제25조(휴학)")
    assert "2026-03-01(일·지남)" in k1["header"]
    assert k1["header"].endswith("https://www.inu.ac.kr/inu/1560/subview.do")
    assert k1["date"] == "2026-03-01(일·지남)"
    assert "expired" not in k1

    assert "공지 첨부" in k2["header"] and "휴학안내.pdf" in k2["header"] and "지난 학기 기준" in k2["header"]
    assert k2["expired"] is True
    assert k2["valid_until"].startswith("2026-08-31(월")
    assert "8/29(" in k2["text"]  # 본문 날짜에도 요일이 붙는다
    assert "expired_note" in out
    assert "fallback" not in out


@pytest.mark.asyncio
async def test_unauthorized_falls_back_to_inuchat_chat(monkeypatch):
    calls = []

    async def fake_execute(self, params, context=None):
        calls.append((self.endpoint, params))
        return {"success": True, "data": {"rag_answer": "휴학은 최대 3년입니다.",
                                          "citations": [{"type": "LAW", "title": "학칙 제25조", "url": "https://x"}]}}

    monkeypatch.setattr("app.tools.inuchat.InuAiKnowledgeTool.execute", fake_execute)
    raw = await make_searcher(lambda r: httpx.Response(401, json={"detail": "bad key"})).search({"queries": ["휴학 기간"]})
    out = json.loads(raw)

    assert out["fallback"] is True
    assert out["answer"] == "휴학은 최대 3년입니다."
    assert out["citations"][0]["title"] == "학칙 제25조"
    assert calls == [(f"{BASE}/inuchat/chat", {"question": "휴학 기간"})]


@pytest.mark.asyncio
async def test_server_error_fallback_failure_returns_error(monkeypatch):
    async def fake_execute(self, params, context=None):
        return {"success": False, "error": "HTTP 503"}

    monkeypatch.setattr("app.tools.inuchat.InuAiKnowledgeTool.execute", fake_execute)
    out = json.loads(await make_searcher(lambda r: httpx.Response(502)).search({"queries": ["전과"]}))
    assert out["fallback"] is True
    assert "error" in out and "HTTP 502" in out["error"]
    assert "search_notices" in out["note"]


@pytest.mark.asyncio
async def test_timeout_returns_error_message_without_fallback(monkeypatch):
    async def must_not_run(self, params, context=None):
        raise AssertionError("timeout should not fall back")

    monkeypatch.setattr("app.tools.inuchat.InuAiKnowledgeTool.execute", must_not_run)

    def handler(request):
        raise httpx.ReadTimeout("slow", request=request)

    out = json.loads(await make_searcher(handler).search({"queries": ["졸업 요건"]}))
    assert "시간 초과(8초)" in out["error"]
    assert out["note"] == "search_notices나 browser_open으로 원문을 확인하세요"


@pytest.mark.asyncio
async def test_empty_results_and_missing_queries():
    out = json.loads(await make_searcher(lambda r: httpx.Response(200, json={"results": []})).search({"queries": ["x"]}))
    assert out["count"] == 0 and "hint" in out

    out = json.loads(await make_searcher(lambda r: httpx.Response(200, json=SAMPLE)).search({}))
    assert "error" in out


def test_schema_shape():
    fn = search_knowledge_schema()["function"]
    assert fn["name"] == "search_knowledge"
    assert fn["parameters"]["required"] == ["queries"]
    assert "search_notices" in fn["description"]


def test_enabled_flag_follows_api_key(monkeypatch):
    monkeypatch.setattr(ks.settings, "AI_SERVER_INTERNAL_API_KEY", "")
    assert ks.knowledge_search_enabled() is False
    monkeypatch.setattr(ks.settings, "AI_SERVER_INTERNAL_API_KEY", "  ")
    assert ks.knowledge_search_enabled() is False
    monkeypatch.setattr(ks.settings, "AI_SERVER_INTERNAL_API_KEY", KEY)
    assert ks.knowledge_search_enabled() is True


def test_prompt_rules_only_when_enabled(monkeypatch):
    from app.agent.prompts import build_agent_system_prompt

    monkeypatch.setattr(ks.settings, "AI_SERVER_INTERNAL_API_KEY", "")
    assert "search_knowledge" not in build_agent_system_prompt("WEB", True)
    monkeypatch.setattr(ks.settings, "AI_SERVER_INTERNAL_API_KEY", KEY)
    prompt = build_agent_system_prompt("WEB", True)
    assert "search_knowledge를 먼저" in prompt and "지난 학기 기준" in prompt


def test_citation_keeps_regulation_name_and_article():
    from datetime import date
    from app.agent.knowledge_search import format_results

    payload = {"results": [
        {"id": "K1", "source": "law", "title": "인천대학교 학칙 제11장 교과이수와 졸업 제56조(취득학점수)",
         "regulation": "인천대학교 학칙", "url": "https://www.law.go.kr/x", "text": "① 기준취득학점은 17학점부터"},
        {"id": "K2", "source": "static", "title": "수업 수강신청 - 수강신청",
         "url": "https://www.inu.ac.kr/inu/653/subview.do", "text": "신청학점"},
    ]}
    out = format_results(payload, today=date(2026, 12, 12))
    assert out["results"][0]["cite"] == "인천대학교 학칙 제56조(취득학점수) https://www.law.go.kr/x"
    assert out["results"][1]["cite"] == "수업 수강신청 - 수강신청 https://www.inu.ac.kr/inu/653/subview.do"
    assert "cite" in out["cite_note"]


def test_review_keeps_draft_when_review_fails_or_truncates(monkeypatch):
    import asyncio
    from app.agent import answer_review as ar

    draft = "일반휴학은 1회에 한하여 1년 이내로 연기할 수 있습니다. " * 4

    async def short_stream(messages, temperature=None):
        yield "네."

    async def broken_stream(messages, temperature=None):
        raise RuntimeError("down")
        yield ""

    async def good_stream(messages, temperature=None):
        assert "답변 초안" in messages[1]["content"] and "근거" in messages[1]["content"]
        yield "일반휴학은 1회에 한하여 1년 이내로 연기할 수 있습니다. 출처: 인천대학교 학칙 시행세칙 제21조(휴학기간)"

    for stream, expect_draft in ((short_stream, True), (broken_stream, True), (good_stream, False)):
        monkeypatch.setattr(ar.llm_client, "stream_chat", stream)
        out = asyncio.run(ar.review_regulation_answer("휴학 연장 돼?", draft, "근거 text", "2026-12-12"))
        assert (out == draft) is expect_draft
    assert asyncio.run(ar.review_regulation_answer("q", draft, "", "2026-12-12")) == draft


def test_query_expansion_adds_regulation_terms():
    from app.agent.knowledge_search import expand_query

    assert "학업 우수" in expand_query("성적장학금 기준 학점")
    assert expand_query("학고 3번이면 제적") .endswith("학사경고")
    assert expand_query("휴학 최대 기간") == "휴학 최대 기간"


def test_evidence_ids_are_stripped():
    from app.agent.runtime import _EVIDENCE_ID_RE

    text = "편입학한 자는 전과할 수 없습니다. [K2, K5]\n- 전과 안내 https://x [K1]"
    assert _EVIDENCE_ID_RE.sub("", text) == "편입학한 자는 전과할 수 없습니다.\n- 전과 안내 https://x"


def test_law_only_search_also_reads_guidance_pages():
    from app.agent.knowledge_search import _sources

    assert _sources({"sources": ["law"]}) == ["law", "static"]
    assert _sources({"sources": ["notice"]}) == ["notice"]
