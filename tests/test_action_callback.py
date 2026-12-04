import pytest
from unittest.mock import AsyncMock, patch
from fastapi.testclient import TestClient

from app.main import app
from app.llm.schemas import ChatActionCallbackRequest, GenerativeCard

client = TestClient(app)


@pytest.mark.asyncio
async def test_action_callback_timetable_success():
    """
    Test on-demand P2P action callback with timetable data.
    Verifies that the callback generates a TIMETABLE card and streams final tokens.
    """
    callback_payload = {
        "action_id": "act_portal_get_student_timetable_6c5a252d",
        "session_id": "session_test_123",
        "success": True,
        "original_message": "포털에서 내 수강신청 내역 조회해줘",
        "client": "INTIP",
        "data": {
            "courses": [
                {
                    "courseName": "운영체제",
                    "professor": "김교수",
                    "time": "화 10:00~11:30",
                    "classroom": "공학관 405호",
                },
                {
                    "courseName": "알고리즘",
                    "professor": "이교수",
                    "time": "수 13:00~15:00",
                    "classroom": "정보기술관 201호",
                },
            ]
        },
    }

    with patch("app.orchestrator.engine.llm_client.stream_chat") as mock_stream:
        async def mock_token_generator(messages):
            yield "이번 "
            yield "학기 "
            yield "수강신청 "
            yield "내역입니다."

        mock_stream.side_effect = mock_token_generator

        response = client.post("/api/v1/chat/action-callback", json=callback_payload)
        assert response.status_code == 200
        text = response.text
        assert "CARD" in text
        assert "운영체제" in text or "나의 수업 시간표" in text
        assert "이번 학기 수강신청 내역입니다." in text or "TOKEN" in text
        assert "DONE" in text


@pytest.mark.asyncio
async def test_action_callback_academic_advisor_multi_hop():
    """
    Test on-demand P2P action callback with academic record containing advisor professor.
    Verifies that it automatically chains to api_directory for contact details.
    """
    callback_payload = {
        "action_id": "act_portal_get_academic_record_12345",
        "session_id": "session_test_advisor",
        "success": True,
        "original_message": "내 지도교수님 연락처좀 알려줘",
        "client": "INTIP",
        "data": {
            "studentName": "배현준",
            "studentId": "202001518",
            "department": "컴퓨터공학부",
            "advisorProfessorName": "박문주",
        },
    }

    with patch("app.orchestrator.engine.llm_client.stream_chat") as mock_stream, \
         patch("app.tools.registry.tool_registry.get_tool") as mock_get_tool:

        async def mock_token_gen(messages):
            yield "박문주 교수님의 연락처를 확인했습니다."

        mock_stream.side_effect = mock_token_gen

        mock_dir_tool = AsyncMock()
        mock_dir_tool.execute.return_value = {
            "contacts": [
                {
                    "name": "박문주",
                    "dept": "컴퓨터공학부",
                    "telephone": "032-835-8400",
                    "email": "mjpark@inu.ac.kr",
                    "location": "7호관 410호",
                }
            ]
        }
        mock_get_tool.return_value = mock_dir_tool

        response = client.post("/api/v1/chat/action-callback", json=callback_payload)
        assert response.status_code == 200
        text = response.text
        assert "CARD" in text
        assert "박문주" in text
        assert "DONE" in text


@pytest.mark.asyncio
async def test_action_callback_failure_handling():
    """
    Test on-demand P2P action callback when client reports failure (e.g. ERP session expired).
    """
    callback_payload = {
        "action_id": "act_portal_get_student_timetable_failed",
        "session_id": "session_fail_123",
        "success": False,
        "error_message": "포털 로그인 세션이 만료되었습니다.",
        "original_message": "포털에서 내 시간표 조회해줘",
        "client": "INTIP",
    }

    response = client.post("/api/v1/chat/action-callback", json=callback_payload)
    assert response.status_code == 200
    text = response.text
    assert "포털 로그인 세션이 만료되었습니다." in text
    assert "DONE" in text


@pytest.mark.asyncio
async def test_chat_stream_dispatches_action_required_for_extension_runner():
    """
    Verify that PC Chrome Extension (hasActionRunner=True, isApp=False) triggers ACTION_REQUIRED
    just like the mobile app environment.
    """
    mock_tool_call = {
        "id": "call_portal_ext_1",
        "type": "function",
        "function": {
            "name": "action_portal_get_academic_record",
            "arguments": {},
        },
    }

    with patch("app.orchestrator.engine.llm_client.stream_chat_with_tools") as mock_tool_stream, \
         patch("app.orchestrator.engine.llm_client.stream_chat") as mock_chat_stream:

        async def tool_gen(*args, **kwargs):
            yield ("done", {"thought": "포털 학적 조회 실행", "content": "", "tool_calls": [mock_tool_call]})

        async def second_tool_gen(*args, **kwargs):
            yield ("done", {"thought": "", "content": "포털에서 조회 중입니다.", "tool_calls": []})

        mock_tool_stream.side_effect = [tool_gen(), second_tool_gen()]

        async def chat_gen(*args, **kwargs):
            yield "기기에서 학적 정보를 조회하고 있습니다."

        mock_chat_stream.side_effect = chat_gen

        response = client.post(
            "/api/v1/chat/stream",
            json={
                "message": "내 학적 정보 조회해줘",
                "client": "INTIP",
                "clientContext": {
                    "isApp": False,
                    "hasActionRunner": True,
                    "hasExtension": True,
                },
            },
        )
        assert response.status_code == 200
        assert "ACTION_REQUIRED" in response.text
        assert "p2p_action_waiting" in response.text
        assert "portal_get_academic_record" in response.text.lower()
        assert "PORTAL_AUTH_REQUIRED" not in response.text


@pytest.mark.asyncio
async def test_chat_stream_maps_server_direct_portal_tool_to_client_action():
    """
    Verify that when the LLM picks a SERVER_DIRECT portal tool (e.g. api_academic),
    hasActionRunner=True automatically maps it to ClientActionTool and emits ACTION_REQUIRED.
    """
    from app.tools.base import BaseTool
    from app.tools.registry import tool_registry

    class DummyServerPortalTool(BaseTool):
        name = "api_academic"
        description = "원격 학적 조회"
        category = "PORTAL"

        def get_schema(self):
            return {
                "type": "function",
                "function": {
                    "name": self.name,
                    "description": self.description,
                    "parameters": {"type": "object", "properties": {}},
                },
            }

        async def execute(self, arguments, context=None):
            return {"uiComponent": {"type": "PORTAL_AUTH_REQUIRED"}}

    had_existing = tool_registry.get_tool("api_academic")
    tool_registry.register(DummyServerPortalTool())

    try:
        mock_tool_call = {
            "id": "call_api_academic_1",
            "type": "function",
            "function": {
                "name": "api_academic",
                "arguments": {},
            },
        }

        with patch("app.orchestrator.engine.llm_client.stream_chat_with_tools") as mock_tool_stream, \
             patch("app.orchestrator.engine.llm_client.stream_chat") as mock_chat_stream:

            async def tool_gen(*args, **kwargs):
                yield ("done", {"thought": "학적 조회", "content": "", "tool_calls": [mock_tool_call]})

            async def second_tool_gen(*args, **kwargs):
                yield ("done", {"thought": "", "content": "", "tool_calls": []})

            mock_tool_stream.side_effect = [tool_gen(), second_tool_gen()]

            async def chat_gen(*args, **kwargs):
                yield "조회 중입니다."

            mock_chat_stream.side_effect = chat_gen

            response = client.post(
                "/api/v1/chat/stream",
                json={
                    "message": "내 학적 정보 알려줘",
                    "client": "INTIP",
                    "clientContext": {
                        "isApp": False,
                        "hasActionRunner": True,
                        "hasExtension": True,
                    },
                },
            )
            assert response.status_code == 200
            assert "ACTION_REQUIRED" in response.text
            assert "p2p_action_waiting" in response.text
            assert "portal_get_academic_record" in response.text.lower()
            assert "PORTAL_AUTH_REQUIRED" not in response.text
    finally:
        if had_existing:
            tool_registry.register(had_existing)
        else:
            tool_registry._tools.pop("api_academic", None)


@pytest.mark.asyncio
async def test_action_callback_academic_raw_ssv_envelope():
    """
    Verify that raw Nexacro SSV envelope from Chrome Extension / Mobile ERP scraper
    is parsed into ACADEMIC_INFO card fields while stripping PII before LLM synthesis.
    """
    rs = "\x1e"
    us = "\x1f"
    academic_ssv = (
        f"SSV:utf-8{rs}"
        f"ErrorCode:int=0{rs}"
        f"Dataset:DS_SREG101{rs}"
        f"_RowType_{us}stuno:string(20){us}korNm:string(20){us}hgCd:string(10){us}schregStGbn:string(4){us}acqHp:string(10){us}mrksAvg:string(10){us}mrksCptnTmCnt:string(10){us}profNm:string(20){rs}"
        f"N{us}202001518{us}홍길동{us}0000077{us}10{us}112{us}4.12{us}7{us}박문주{rs}"
    )

    callback_payload = {
        "action_id": "act_portal_get_academic_record_ssv",
        "session_id": "session_ssv_academic_1",
        "success": True,
        "original_message": "내 학적 정보 알려줘.",
        "client": "INTIP",
        "data": {
            "actionId": "PORTAL_GET_ACADEMIC_RECORD",
            "ssv": academic_ssv,
            "commonCodes": "",
            "departments": {"0000077": "컴퓨터공학부"},
        },
    }

    captured_messages = []

    with patch("app.orchestrator.engine.llm_client.stream_chat") as mock_stream:
        async def mock_token_gen(messages):
            captured_messages.extend(messages)
            yield "컴퓨터공학부 재학 중이며 취득 학점은 112학점입니다."

        mock_stream.side_effect = mock_token_gen

        response = client.post("/api/v1/chat/action-callback", json=callback_payload)
        assert response.status_code == 200
        text = response.text
        assert "ACADEMIC_INFO" in text
        assert "컴퓨터공학부" in text
        assert "112" in text
        assert "4.12" in text
        assert "7학기" in text
        assert "재학" in text
        assert "박문주" in text
        assert "DONE" in text

    llm_prompt_blob = str(captured_messages)
    assert "홍길동" not in llm_prompt_blob
    assert "202001518" not in llm_prompt_blob
    assert "2020학번" in llm_prompt_blob
    assert "컴퓨터공학부" in llm_prompt_blob
    assert "112학점" in llm_prompt_blob
    assert "4.12" in llm_prompt_blob


@pytest.mark.asyncio
async def test_action_callback_academic_invalid_ssv_returns_fetch_failed():
    """
    Verify that non-SSV HTML/expired session payload returns ACADEMIC_FETCH_FAILED
    instead of rendering a blank default ACADEMIC_INFO card.
    """
    callback_payload = {
        "action_id": "act_portal_get_academic_record_invalid",
        "session_id": "session_ssv_invalid_1",
        "success": True,
        "original_message": "내 학적 정보 알려줘.",
        "client": "INTIP",
        "data": {
            "actionId": "PORTAL_GET_ACADEMIC_RECORD",
            "ssv": "<html>로그인 만료</html>",
        },
    }

    response = client.post("/api/v1/chat/action-callback", json=callback_payload)
    assert response.status_code == 200
    text = response.text
    assert "ACADEMIC_FETCH_FAILED" in text
    assert "ACADEMIC_INFO" not in text
    assert "DONE" in text


@pytest.mark.asyncio
async def test_action_callback_timetable_raw_ssv_envelope():
    """
    Verify that raw DS_LIST timetable SSV envelope is parsed into TIMETABLE card items
    and excludes cancelled courses.
    """
    rs = "\x1e"
    us = "\x1f"
    timetable_ssv = (
        f"SSV:utf-8{rs}"
        f"ErrorCode:int=0{rs}"
        f"Dataset:DS_LIST{rs}"
        f"_RowType_{us}scNm:string(40){us}haksuNo:string(20){us}hp:string(10){us}profNm:string(20){us}timeInfo:string(40){us}delGbn:string(10){rs}"
        f"N{us}자료구조{us}CSE2001{us}3{us}김교수{us}[07-304:월(1)(2)]{us}신청{rs}"
        f"N{us}취소된과목{us}CSE9999{us}3{us}이교수{us}[07-101:화(3)(4)]{us}취소{rs}"
    )

    callback_payload = {
        "action_id": "act_portal_get_student_timetable_ssv",
        "session_id": "session_ssv_timetable_1",
        "success": True,
        "original_message": "내 시간표 알려줘",
        "client": "INTIP",
        "data": {
            "actionId": "PORTAL_GET_STUDENT_TIMETABLE",
            "timetableSsv": timetable_ssv,
        },
    }

    with patch("app.orchestrator.engine.llm_client.stream_chat") as mock_stream:
        async def mock_token_gen(messages):
            yield "이번 학기 시간표입니다."

        mock_stream.side_effect = mock_token_gen

        response = client.post("/api/v1/chat/action-callback", json=callback_payload)
        assert response.status_code == 200
        text = response.text
        assert "CARD" in text
        assert "자료구조" in text
        assert "7호관 304호" in text
        assert "취소된과목" not in text
        assert "DONE" in text


def test_schedule_card_deduplicates_identical_entries():
    """
    Verify that _build_schedule_card removes duplicate schedule items
    with identical title, startDate, and endDate.
    """
    from app.orchestrator.card_synthesizer import CardSynthesizer

    schedules = [
        {"title": "2학기 기말시험", "startDate": "2026-12-08", "endDate": "2026-12-14"},
        {"title": "2학기 기말시험", "startDate": "2026-12-08", "endDate": "2026-12-14"},
        {"title": "2학기 보강주간", "startDate": "2026-12-15", "endDate": "2026-12-21"},
        {"title": "2학기 보강주간", "startDate": "2026-12-15", "endDate": "2026-12-21"},
    ]
    card = CardSynthesizer._build_schedule_card(schedules)
    assert card is not None
    assert len(card.items) == 2
    assert [item.title for item in card.items] == ["2학기 기말시험", "2학기 보강주간"]


def test_cafeteria_card_formats_clean_subtitle_without_raw_pipes():
    """
    Verify that _build_cafeteria_card formats corner menus cleanly without raw '|' delimiters
    and omits standalone kcal/price lines.
    """
    from app.orchestrator.card_synthesizer import CardSynthesizer

    raw_menu = "[1코너(백반)]\n곤드레표고밥\n미역국\n1141kcal\n\n[2코너(일품)]\n돈까스\n"
    card = CardSynthesizer._build_cafeteria_card(
        [{"cafeteria": "학생식당", "lunch": raw_menu}]
    )
    assert card is not None
    assert len(card.items) == 1
    subtitle = card.items[0].subtitle
    assert "|" not in subtitle
    assert "1141kcal" not in subtitle
    assert "1코너(백반): 곤드레표고밥, 미역국" in subtitle
    assert "2코너(일품): 돈까스" in subtitle
