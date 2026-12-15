import pytest
from app.tools.inuchat import InuAiKnowledgeTool
from app.orchestrator.pruner import ToolPruner


def test_inuchat_pruning():
    tool = InuAiKnowledgeTool()
    assert tool.name == "inuai_knowledge_search"
    assert tool.category == "INU_AI_KNOWLEDGE"

    pruned = ToolPruner.prune("컴퓨터공학부 졸업 요건 알려줘", [tool], client="INTIP")
    assert len(pruned) == 1
    assert pruned[0].name == "inuai_knowledge_search"


def test_inuchat_citations_extraction():
    tool = InuAiKnowledgeTool()
    sample_text = "제37조 및 제14조에 따라 [2024학년도 동계 계절학기 수강신청 안내](https://www.inu.ac.kr/inu/666/subview.do) 공지 참조"
    citations = tool._extract_citations(sample_text)
    assert len(citations) >= 2
    types = [c["type"] for c in citations]
    assert "URL" in types
    assert "LAW" in types

    url_cit = next(c for c in citations if c["type"] == "URL")
    assert url_cit["title"] == "2024학년도 동계 계절학기 수강신청 안내"
    assert url_cit["url"] == "https://www.inu.ac.kr/inu/666/subview.do"


def test_academic_card_synthesis_normalization():
    from app.orchestrator.card_synthesizer import CardSynthesizer
    sample_academic = {
        "koreanName": "홍길동",
        "studentId": "202101234",
        "departmentName": "컴퓨터공학부",
        "collegeName": "정보기술대학",
        "enrollmentStatus": "재학",
        "latestEnrollmentChange": "졸업유예",
        "completedSemesterCount": "8학기",
        "acquiredCredits": "140",
        "gradeAverage": "4.24",
        "advisorProfessorName": "김교수",
    }
    card = CardSynthesizer.synthesize_for_domain(
        domain="PORTAL",
        tool_name="PORTAL_GET_ACADEMIC_RECORD",
        data=sample_academic,
        query="내 학적 정보",
    )
    assert card is not None
    assert card.card_type == "COMPONENT_CARD"
    assert card.type == "ACADEMIC_INFO"
    data = card.data
    assert data["koreanName"] == "홍길동"
    assert data["advisorProfessorName"] == "김교수"
    assert data["departmentName"] == "컴퓨터공학부"
    assert data["gradeAverage"] == "4.24"
    assert data["latestEnrollmentChange"] == "졸업유예"


def test_inuchat_tool_passes_history_and_session_id(monkeypatch):
    import asyncio
    import httpx
    from app.tools.inuchat import InuAiKnowledgeTool

    captured = {}

    class _FakeResp:
        status_code = 200
        text = "제2기숙사 택배실은 지하 1층입니다."

    class _FakeAsyncClient:
        def __init__(self, *args, **kwargs):
            pass

        async def __aenter__(self):
            return self

        async def __aexit__(self, *args):
            return False

        async def post(self, url, json=None, headers=None):
            captured["url"] = url
            captured["json"] = json
            return _FakeResp()

    monkeypatch.setattr(httpx, "AsyncClient", _FakeAsyncClient)
    tool = InuAiKnowledgeTool(base_url="http://ai.local")
    res = asyncio.run(
        tool.execute(
            {"question": "택배실 어디야?"},
            context={
                "inuchat_history": [{"role": "user", "content": "나 2기숙사 살아"}],
                "session_id": "sess-123",
            },
        )
    )
    assert res["success"] is True
    assert captured["json"]["history"] == [{"role": "user", "content": "나 2기숙사 살아"}]
    assert captured["json"]["sessionId"] == "sess-123"


def test_inuchat_infer_url_title_supports_new_dorm_urls():
    tool = InuAiKnowledgeTool()
    assert tool._infer_url_title("https://www.inu.ac.kr/sites/dorm/index.do", "") == "생활원(기숙사) 공지 및 안내"
    assert tool._infer_url_title("https://www.inu.ac.kr/bbs/dorm/2003/12345/artclView.do", "") == "생활원(기숙사) 공지 및 안내"


def test_inuchat_citation_card_tags():
    from app.orchestrator.card_synthesizer import CardSynthesizer

    card = CardSynthesizer._build_inuchat_citation_card(
        {
            "citations": [
                {"type": "LAW", "title": "학칙 제23조", "url": "https://www.inu.ac.kr/inu/1560/subview.do"},
                {"type": "ADMIN", "title": "기숙사 택배 FAQ", "url": "https://www.inu.ac.kr/sites/dorm/index.do"},
                {"type": "STATIC", "title": "생활원 안내", "url": "https://www.inu.ac.kr/dorm/6515/subview.do"},
                {"type": "URL", "title": "학사 공지", "url": "https://www.inu.ac.kr/bbs/inu/1/artclView.do"},
            ]
        }
    )
    assert card is not None
    tags = [item.tag for item in card.items]
    assert tags == ["공식학칙", "공식FAQ", "학교안내", "공지출처"]


def test_runtime_extract_anonymized_academic_and_history():
    from app.agent.runtime import _extract_anonymized_academic_context, _extract_inuchat_history
    from app.agent.state import AgentTask

    task = AgentTask(
        messages=[
            {"role": "user", "content": "내 학적 알려줘"},
            {"role": "assistant", "content": "조회할게요."},
            {
                "role": "tool",
                "name": "action_portal_get_academic_record",
                "content": '{"koreanName": "홍길동", "studentId": "202201234", "entryYear": 2022, "departmentName": "컴퓨터공학부", "enrollmentStatus": "재학"}',
            },
            {"role": "user", "content": "졸업요건 알려줘"},
        ]
    )
    ac = _extract_anonymized_academic_context(task)
    assert ac == {"entryYear": 2022, "departmentName": "컴퓨터공학부", "enrollmentStatus": "재학"}
    assert "koreanName" not in ac
    assert "studentId" not in ac

    hist = _extract_inuchat_history(task)
    assert hist == [
        {"role": "user", "content": "내 학적 알려줘"},
        {"role": "assistant", "content": "조회할게요."},
    ]


