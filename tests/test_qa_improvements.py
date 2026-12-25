"""
Regression tests for QA report improvements:
1. Schema-driven parameter coercion (minimum clamping, sort normalization, undeclared key stripping)
2. Universal AUTH_REQUIRED card synthesis (TIMETABLE + AUTH_REQUIRED -> PORTAL_AUTH_REQUIRED)
3. Channel-aware prompts (web is_app=False vs app is_app=True)
4. Retriever lexical boost gating (preventing '메뉴' keyword bleed)
5. Out-of-scope guardrail context & category-specific refusal messages
"""
from unittest.mock import AsyncMock, MagicMock, patch
import httpx
import pytest

from app.tools.coercer import SchemaCoercer
from app.tools.base import BaseTool
from app.tools.openapi import OpenApiTool
from app.orchestrator.card_synthesizer import CardSynthesizer
from app.orchestrator.retriever import SemanticToolRetriever
from app.orchestrator.prompts import (
    classify_out_of_scope,
    is_out_of_scope_question,
    get_out_of_scope_refusal_message,
    get_system_prompt_for_client,
    get_tool_orchestration_prompt,
)


def test_schema_coercer_enforces_minimum_and_sort_and_strips_unknown():
    schema = {
        "type": "object",
        "properties": {
            "page": {"type": "integer", "minimum": 1, "default": 1},
            "sort": {"type": "string", "default": "date"},
            "category": {"type": "string"},
        },
    }
    coerced = SchemaCoercer.coerce(
        schema,
        {"page": 0, "sort": "latest", "category": "학사", "hallucinated_param": "foo"},
    )
    assert coerced["page"] == 1
    assert coerced["sort"] == "date"
    assert coerced["category"] == "학사"
    assert "hallucinated_param" not in coerced

    coerced_views = SchemaCoercer.coerce(schema, {"page": -3, "sort": "조회순"})
    assert coerced_views["page"] == 1
    assert coerced_views["sort"] == "view"


def test_card_synthesizer_timetable_auth_required_returns_portal_auth_card():
    card = CardSynthesizer.synthesize_for_domain(
        domain="TIMETABLE",
        data="AUTH_REQUIRED",
        query="이번 학기 내 시간표 보여줘",
    )
    assert card is not None
    assert card.type == "PORTAL_AUTH_REQUIRED"


def test_card_synthesizer_lms_auth_required_returns_portal_auth_card():
    card = CardSynthesizer.synthesize_for_domain(
        domain="LMS",
        data="AUTH_REQUIRED",
        query="이러닝 과제 확인해줘",
    )
    assert card is not None
    assert card.type == "PORTAL_AUTH_REQUIRED"


def test_prompts_channel_aware_web_vs_app():
    web_prompt = get_system_prompt_for_client("INTIP", tool_summary="", is_app=False)
    assert "인팁 앱의 [시간표] 탭" not in web_prompt
    assert "상단 [포털 연동] 버튼" in web_prompt
    assert "등록금 고지서(또는 장학금 상세 내역) 직접 조회를 지원하지 않습니다" not in web_prompt

    app_prompt = get_system_prompt_for_client("INTIP", tool_summary="", is_app=True)
    assert "인팁 앱의 **[시간표]** 탭" in app_prompt

    orch_prompt = get_tool_orchestration_prompt("INTIP")
    for expected_tool in [
        "action_portal_get_academic_record",
        "action_dorm_apply_sleepover",
        "action_lib_renew_seat",
        "action_portal_download_syllabus",
        "action_lms_get_courses",
    ]:
        assert expected_tool in orch_prompt


class _DummyTool(BaseTool):
    def __init__(self, name: str, description: str, category: str = "GENERAL"):
        self.name = name
        self.description = description
        self.category = category

    def get_schema(self):
        return {
            "type": "function",
            "function": {
                "name": self.name,
                "description": self.description,
                "parameters": {"type": "object", "properties": {}},
            },
        }

    async def execute(self, arguments, context):
        return {}


def test_retriever_gates_lexical_boost_for_unrelated_menu_keyword():
    retriever = SemanticToolRetriever()
    cafeteria_tool = _DummyTool(
        "api_getCafeteriaMenu",
        "오늘 학생식당과 기숙사 식당 학식 메뉴를 조회합니다.",
        category="CAFETERIA",
    )
    browse_tool = _DummyTool(
        "campus_client_browse",
        "STARinU 비교과 프로그램, 취창업 동아리 신청 페이지 등 인천대 사이트를 탐색합니다.",
        category="CAMPUS_BROWSE",
    )
    site_tool = _DummyTool(
        "lookup_campus_sites",
        "인천대학교 공식 사이트 URL과 메뉴 구조를 조회합니다.",
        category="CAMPUS_BROWSE",
    )
    retriever.index_tools_sync([cafeteria_tool, browse_tool, site_tool])
    selected = retriever.retrieve_sync("STARinU에서 취창업 동아리 신청 메뉴 찾아줘", top_k=2)
    selected_names = [t.name for t in selected]
    assert "campus_client_browse" in selected_names or "lookup_campus_sites" in selected_names
    assert selected_names[0] != "api_getCafeteriaMenu"


def test_out_of_scope_guardrail_library_python_and_other_univ_message():
    # Library book search about Python must NOT be blocked
    assert classify_out_of_scope("도서관에서 '파이썬' 관련 책 검색해줄 수 있어?") is None
    assert is_out_of_scope_question("도서관에서 '파이썬' 관련 책 검색해줄 수 있어?") is False

    # Coding query must still be blocked
    assert classify_out_of_scope("파이썬으로 퀵소트 코드 짜줘") == "coding"
    assert "코딩, 수학 문제 풀이" in get_out_of_scope_refusal_message("coding")

    # Other university query gets university-specific refusal without coding/math mention
    reason = classify_out_of_scope("서울대 입학처 전화번호 알려줘")
    assert reason == "other_univ"
    msg = get_out_of_scope_refusal_message(reason)
    assert "타 대학" in msg
    assert "코딩, 수학 문제 풀이" not in msg


def test_empty_timetable_card_respects_is_app_flag():
    web_card = CardSynthesizer.synthesize_for_domain("TIMETABLE", data=[], is_app=False)
    assert web_card is not None
    assert web_card.items[0].subtitle == "포털에 등록된 이번 학기 수강신청 내역이 없습니다."
    assert web_card.items[0].link is None
    assert "인팁" not in web_card.items[0].subtitle

    app_card = CardSynthesizer.synthesize_for_domain("TIMETABLE", data=[], is_app=True)
    assert app_card is not None
    assert "인팁 [시간표] 탭" in app_card.items[0].subtitle


def test_orchestration_prompt_includes_v2_guardrails():
    orch = get_tool_orchestration_prompt("INTIP")
    assert "신청 메뉴" in orch
    assert "action_dorm_apply_sleepover" in orch
    assert "courseOfferingId" in orch
    assert "즉시 `action_portal_download_syllabus`를 호출" in orch


@pytest.mark.asyncio
async def test_openapi_course_offerings_retries_400_deptname_as_keyword():
    tool = OpenApiTool(
        name="api_getCourseOfferings",
        description="개설 교과목 조회",
        method="GET",
        path="/api/course-offerings",
        parameters_schema={
            "type": "object",
            "properties": {
                "year": {"type": "integer"},
                "term": {"type": "string"},
                "deptName": {"type": "string"},
                "keyword": {"type": "string"},
            },
        },
        category="COURSE",
    )

    resp_400 = MagicMock(spec=httpx.Response)
    resp_400.status_code = 400
    resp_400.text = '{"data":-1,"msg":"잘못된 입력값입니다."}'

    resp_200 = MagicMock(spec=httpx.Response)
    resp_200.status_code = 200
    resp_200.json.return_value = {"data": {"content": []}}

    mock_client = AsyncMock()
    mock_client.get = AsyncMock(side_effect=[resp_400, resp_200])
    mock_client.__aenter__ = AsyncMock(return_value=mock_client)
    mock_client.__aexit__ = AsyncMock(return_value=False)

    with patch("app.tools.openapi.httpx.AsyncClient", return_value=mock_client):
        res = await tool.execute({"year": 2026, "term": "SECOND", "deptName": "일어일문학과"}, {})

    assert mock_client.get.call_count == 2
    second_params = mock_client.get.call_args_list[1].kwargs["params"]
    assert "deptName" not in second_params
    assert second_params["keyword"] == "일어일문학과"
    assert isinstance(res, dict) and "error" not in res


def test_haeyoche_tone_prompts_and_policy_guards():
    from app.agent.answer_review import REVIEW_SYSTEM
    from app.agent.policy import is_false_completion_after_decline, is_zero_tool_allowed_turn
    from app.agent.prompts import build_agent_system_prompt
    from app.orchestrator.prompts import get_system_prompt_for_client

    agent_prompt = build_agent_system_prompt("WEB", has_action_runner=False)
    orch_prompt = get_system_prompt_for_client("WEB", is_app=False)
    for prompt in (agent_prompt, REVIEW_SYSTEM, orch_prompt):
        assert "해요체" in prompt
        assert "확인해요" in prompt and "확인해 주세요" in prompt

    assert is_false_completion_after_decline("취소했지만 알림을 등록했어요.") is True
    assert is_false_completion_after_decline("취소했으니 기존 설정이 그대로 유지돼요.") is True
    assert is_false_completion_after_decline("실행하지 않았어요. 다른 조건으로 바꿀까요?") is False

    assert is_zero_tool_allowed_turn("외부 질문", "도움을 드리기 어려워요.") is True
    assert is_zero_tool_allowed_turn("외부 질문", "답해 드리기 어려워요.") is True


