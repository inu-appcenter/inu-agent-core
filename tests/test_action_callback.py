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


def test_resolve_tool_display_name_syllabus_not_bus():
    """
    Verify that 'syllabus' does not accidentally match the 'bus' display name branch.
    """
    from app.orchestrator.engine import resolve_tool_display_name

    course_label = resolve_tool_display_name("COURSE", "api_getSyllabus")
    unknown_label = resolve_tool_display_name("UNKNOWN", "api_getSyllabus")
    bus_label = resolve_tool_display_name("UNKNOWN", "api_getBusArrivals")

    assert "버스" not in course_label
    assert "버스" not in unknown_label
    assert "강의계획서" in unknown_label
    assert "버스" in bus_label


@pytest.mark.asyncio
async def test_portal_routing_maps_all_six_intents():
    """
    Verify that when hasActionRunner=True and LLM picks generic academic/portal tool,
    all 6 personalized portal intents route to their dedicated PORTAL_GET_* actions.
    """
    from app.tools.base import BaseTool
    from app.tools.registry import tool_registry

    class DummyAcademicTool(BaseTool):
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
    tool_registry.register(DummyAcademicTool())

    cases = [
        ("내 시간표 알려줘", "portal_get_student_timetable"),
        ("전체 성적표 알려줘", "portal_get_grade_report"),
        ("이번 학기 성적 확인해줘", "portal_get_semester_grades"),
        ("장학금 수혜 내역 조회해줘", "portal_get_scholarship"),
        ("등록금 납부 내역 확인해줘", "portal_get_tuition"),
        ("기숙사 사생 정보 알려줘", "portal_get_dormitory_student_info"),
    ]

    try:
        for query_text, expected_action_substr in cases:
            mock_tool_call = {
                "id": "call_api_academic_routing",
                "type": "function",
                "function": {"name": "api_academic", "arguments": {}},
            }

            with patch("app.orchestrator.engine.llm_client.stream_chat_with_tools") as mock_tool_stream, \
                 patch("app.orchestrator.engine.llm_client.stream_chat") as mock_chat_stream:

                async def tool_gen(*args, **kwargs):
                    yield ("done", {"thought": "포털 조회", "content": "", "tool_calls": [mock_tool_call]})

                async def second_tool_gen(*args, **kwargs):
                    yield ("done", {"thought": "", "content": "", "tool_calls": []})

                mock_tool_stream.side_effect = [tool_gen(), second_tool_gen()]

                async def chat_gen(*args, **kwargs):
                    yield "조회 중입니다."

                mock_chat_stream.side_effect = chat_gen

                response = client.post(
                    "/api/v1/chat/stream",
                    json={
                        "message": query_text,
                        "client": "WEB",
                        "clientContext": {
                            "isApp": False,
                            "hasActionRunner": True,
                            "hasExtension": True,
                        },
                    },
                )
                assert response.status_code == 200
                assert "ACTION_REQUIRED" in response.text
                assert expected_action_substr in response.text.lower(), (
                    f"Expected '{expected_action_substr}' for '{query_text}', got: {response.text}"
                )
    finally:
        if had_existing:
            tool_registry.register(had_existing)
        else:
            tool_registry._tools.pop("api_academic", None)


def test_directory_and_lost_property_cards_dedup_and_no_pipes():
    """
    Verify directory card deduplicates identical entries and both directory
    and lost property cards use ' · ' instead of raw '|' delimiters.
    """
    from app.orchestrator.card_synthesizer import CardSynthesizer

    dir_card = CardSynthesizer._build_directory_card(
        [
            {"name": "박문주", "phoneNumber": "032-835-8400", "officeLocation": "7호관 410호"},
            {"name": "박문주", "phoneNumber": "032-835-8400", "officeLocation": "7호관 410호"},
        ]
    )
    assert dir_card is not None
    assert len(dir_card.items) == 1
    assert "|" not in dir_card.items[0].subtitle

    lost_card = CardSynthesizer._build_lost_property_card(
        [{"title": "검정 지갑", "location": "학산도서관 1층", "date": "2026-12-04"}]
    )
    assert lost_card is not None
    assert "|" not in lost_card.items[0].subtitle


@pytest.mark.asyncio
async def test_401_tool_error_emits_auth_required_not_server_delay():
    """
    Verify that Case B tool returning 401 error emits AUTH_REQUIRED card
    and informs user that login is required instead of reporting server delay.
    """
    from app.tools.base import BaseTool
    from app.tools.registry import tool_registry

    class Dummy401ReminderTool(BaseTool):
        name = "api_getReminders_test"
        description = "리마인더 조회"
        category = "REMINDER"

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
            return {"error": "API request failed with status 401", "status_code": 401}

    tool_registry.register(Dummy401ReminderTool())
    captured_messages = []

    try:
        mock_tool_call = {
            "id": "call_401_reminder",
            "type": "function",
            "function": {"name": "api_getReminders_test", "arguments": {}},
        }

        with patch("app.orchestrator.engine.llm_client.stream_chat_with_tools") as mock_tool_stream, \
             patch("app.orchestrator.engine.llm_client.stream_chat") as mock_chat_stream:

            async def tool_gen(*args, **kwargs):
                yield ("done", {"thought": "리마인더 조회", "content": "", "tool_calls": [mock_tool_call]})

            async def second_tool_gen(*args, **kwargs):
                yield ("done", {"thought": "", "content": "", "tool_calls": []})

            mock_tool_stream.side_effect = [tool_gen(), second_tool_gen()]

            async def chat_gen(messages, *args, **kwargs):
                captured_messages.extend(messages)
                yield "로그인이 필요한 기능입니다."

            mock_chat_stream.side_effect = chat_gen

            response = client.post(
                "/api/v1/chat/stream",
                json={"message": "내 리마인더 알려줘", "client": "WEB"},
            )
            assert response.status_code == 200
            assert "AUTH_REQUIRED" in response.text
            assert "로그인 필요" in response.text

        prompt_text = str(captured_messages)
        assert "인증 필요 (401 Unauthorized)" in prompt_text
        assert "일시적인 교내 서버 응답 지연" not in prompt_text
    finally:
        tool_registry._tools.pop("api_getReminders_test", None)


def test_resolve_tool_display_name_portal_action_specific():
    """
    Verify portal/library/LMS actions resolve to distinct action-specific display names.
    """
    from app.orchestrator.engine import resolve_tool_display_name

    assert resolve_tool_display_name("PORTAL", "action_portal_get_student_timetable") == "포털 수강신청 시간표"
    assert resolve_tool_display_name("PORTAL", "action_portal_get_semester_grades") == "포털 이번 학기 성적"
    assert resolve_tool_display_name("PORTAL", "action_portal_get_grade_report") == "포털 성적표 및 취득학점"
    assert resolve_tool_display_name("PORTAL", "action_portal_get_scholarship") == "포털 장학금 수혜 내역"
    assert resolve_tool_display_name("PORTAL", "action_portal_get_tuition") == "포털 등록금 납부 내역"
    assert resolve_tool_display_name("PORTAL", "action_portal_get_dormitory_student_info") == "포털 생활원(기숙사) 정보"
    assert resolve_tool_display_name("LIBRARY", "action_lib_get_my_seat") == "학산도서관 내 좌석 정보"


@pytest.mark.asyncio
async def test_action_callback_auth_required_emits_portal_auth_card():
    """
    Verify AUTH_REQUIRED callback failure emits PORTAL_AUTH_REQUIRED card
    instead of ACADEMIC_FETCH_FAILED.
    """
    callback_payload = {
        "action_id": "act_portal_get_scholarship_auth_fail",
        "session_id": "session_auth_fail_1",
        "success": False,
        "error_code": "AUTH_REQUIRED",
        "error_message": "포털 로그인이 필요합니다.",
        "original_message": "장학금 내역 알려줘",
        "client": "INTIP",
        "client_context": {"isApp": False, "hasActionRunner": True},
    }

    response = client.post("/api/v1/chat/action-callback", json=callback_payload)
    assert response.status_code == 200
    text = response.text
    assert "PORTAL_AUTH_REQUIRED" in text
    assert "ACADEMIC_FETCH_FAILED" not in text
    assert "포털 계정 연동하기" in text
    assert "DONE" in text


@pytest.mark.asyncio
async def test_my_settings_tool_returns_401_without_token():
    """
    Verify MySettingsTool returns 401 auth_required error when token is missing.
    """
    from app.tools.notification_tools import MySettingsTool

    tool = MySettingsTool()
    res = await tool.execute({}, {})
    assert isinstance(res, dict)
    assert res.get("status_code") == 401
    assert res.get("auth_required") is True


def test_web_prompt_disallows_relative_home_links_when_not_app():
    """
    Verify INTIP client with isApp=False gets absolute URL instructions instead of /home/... relative paths.
    """
    from app.orchestrator.prompts import get_system_prompt_for_client

    prompt = get_system_prompt_for_client("INTIP", is_app=False)
    assert "https://intip.inuappcenter.kr/home/" in prompt
    assert "isApp=false" in prompt


@pytest.mark.asyncio
async def test_client_action_lib_my_seat_dispatches_action_required():
    """
    Verify action_lib_get_my_seat dispatches ACTION_REQUIRED when hasActionRunner=True.
    """
    mock_tool_call = {
        "id": "call_lib_my_seat_1",
        "type": "function",
        "function": {
            "name": "action_lib_get_my_seat",
            "arguments": {},
        },
    }

    with patch("app.orchestrator.engine.llm_client.stream_chat_with_tools") as mock_tool_stream, \
         patch("app.orchestrator.engine.llm_client.stream_chat") as mock_chat_stream:

        async def tool_gen(*args, **kwargs):
            yield ("done", {"thought": "도서관 내 좌석 조회", "content": "", "tool_calls": [mock_tool_call]})

        async def second_tool_gen(*args, **kwargs):
            yield ("done", {"thought": "", "content": "", "tool_calls": []})

        mock_tool_stream.side_effect = [tool_gen(), second_tool_gen()]

        async def chat_gen(*args, **kwargs):
            yield "좌석 정보를 확인 중입니다."

        mock_chat_stream.side_effect = chat_gen

        response = client.post(
            "/api/v1/chat/stream",
            json={
                "message": "내 도서관 열람실 좌석 예약 상태 확인해줘",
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
        assert "lib_get_my_seat" in response.text.lower()


@pytest.mark.asyncio
async def test_client_action_lib_my_seat_without_runner_does_not_crash():
    """
    Verify calling action_lib_get_my_seat without an action runner (isApp=False, hasActionRunner=False)
    emits PORTAL_AUTH_REQUIRED instead of crashing on ClientActionInstruction JSON serialization.
    """
    mock_tool_call = {
        "id": "call_lib_my_seat_no_runner",
        "type": "function",
        "function": {
            "name": "action_lib_get_my_seat",
            "arguments": {},
        },
    }

    with patch("app.orchestrator.engine.llm_client.stream_chat_with_tools") as mock_tool_stream, \
         patch("app.orchestrator.engine.llm_client.stream_chat") as mock_chat_stream:

        async def tool_gen(*args, **kwargs):
            yield ("done", {"thought": "도서관 내 좌석 조회", "content": "", "tool_calls": [mock_tool_call]})

        async def second_tool_gen(*args, **kwargs):
            yield ("done", {"thought": "", "content": "", "tool_calls": []})

        mock_tool_stream.side_effect = [tool_gen(), second_tool_gen()]

        async def chat_gen(*args, **kwargs):
            yield "포털 계정 연동이 필요합니다."

        mock_chat_stream.side_effect = chat_gen

        response = client.post(
            "/api/v1/chat/stream",
            json={
                "message": "내 도서관 열람실 좌석 예약 상태 확인해줘",
                "client": "INTIP",
                "clientContext": {"isApp": False, "hasActionRunner": False},
            },
        )
        assert response.status_code == 200
        assert "not JSON serializable" not in response.text
        assert "PORTAL_AUTH_REQUIRED" in response.text
        assert "DONE" in response.text


@pytest.mark.asyncio
async def test_empty_exception_message_preserves_exception_type():
    """
    Verify empty-string exceptions like httpx.ReadTimeout('') preserve exception class name.
    """
    import httpx
    from app.tools.mcp_connector import McpRemoteTool
    from app.tools.openapi import OpenApiTool

    mcp_tool = McpRemoteTool(
        name="unifiedSearch",
        description="통합 검색",
        input_schema={"type": "object", "properties": {}},
        mcp_url="https://example.com/mcp",
        category="SEARCH",
    )
    openapi_tool = OpenApiTool(
        name="api_getCourseOfferings",
        description="개설 강의",
        method="GET",
        path="/api/course-offerings",
        parameters_schema={"type": "object", "properties": {}},
        category="COURSE",
    )

    with patch("httpx.AsyncClient.post", side_effect=httpx.ReadTimeout("")):
        mcp_res = await mcp_tool.execute({}, {})
    assert "ReadTimeout" in mcp_res["error"]

    with patch("httpx.AsyncClient.get", side_effect=httpx.ReadTimeout("")):
        api_res = await openapi_tool.execute({}, {})
    assert "ReadTimeout" in api_res["error"]


@pytest.mark.asyncio
async def test_inuchat_pure_query_fast_paths_directly_to_stream_execute():
    """
    Verify pure INUChat query fast-paths directly to stream_execute()
    without waiting for blocking execute(), streaming tokens immediately.
    """
    from app.tools.registry import tool_registry

    inuchat_tool = tool_registry.get_tool("inuai_knowledge_search")
    assert inuchat_tool is not None

    mock_tool_call = {
        "id": "call_inuchat_1",
        "type": "function",
        "function": {
            "name": "inuai_knowledge_search",
            "arguments": {"question": "졸업 요건 알려줘"},
        },
    }

    async def fake_stream_execute(*args, **kwargs):
        yield ("총 졸업이수학점은 ", False, "총 졸업이수학점은 ", [])
        yield ("130학점입니다.", False, "총 졸업이수학점은 130학점입니다.", [])
        yield (
            "",
            True,
            "총 졸업이수학점은 130학점입니다.",
            [{"title": "학사규정", "url": "https://www.inu.ac.kr/rule"}],
        )

    with patch("app.orchestrator.engine.llm_client.stream_chat_with_tools") as mock_tool_stream, \
         patch.object(inuchat_tool, "execute") as mock_exec, \
         patch.object(inuchat_tool, "stream_execute", side_effect=fake_stream_execute) as mock_stream_exec:

        async def tool_gen(*args, **kwargs):
            yield ("done", {"thought": "학칙 검색", "content": "", "tool_calls": [mock_tool_call]})

        mock_tool_stream.side_effect = [tool_gen()]

        response = client.post(
            "/api/v1/chat/stream",
            json={"message": "졸업 요건 알려줘", "client": "INTIP"},
        )
        assert response.status_code == 200
        assert "총 졸업이수학점은 " in response.text
        assert "130학점입니다." in response.text
        assert "CARD" in response.text
        assert "DONE" in response.text
        mock_exec.assert_not_called()
        mock_stream_exec.assert_called_once()


@pytest.mark.asyncio
async def test_action_callback_graduation_query_chains_to_inuchat_with_anonymized_context():
    """
    Verify PORTAL academic callback for graduation requirement query chains directly
    into INUChat stream_execute with anonymized academic context (Zero-PII).
    """
    from app.tools.registry import tool_registry

    inuchat_tool = tool_registry.get_tool("inuai_knowledge_search")
    assert inuchat_tool is not None

    rs = "\x1e"
    us = "\x1f"
    academic_ssv = (
        f"SSV:utf-8{rs}"
        f"ErrorCode:int=0{rs}"
        f"Dataset:DS_SREG101{rs}"
        f"_RowType_{us}stuno:string(20){us}korNm:string(20){us}hgCd:string(10){us}schregStGbn:string(4){us}acqHp:string(10){us}mrksAvg:string(10){us}mrksCptnTmCnt:string(10){us}profNm:string(20){rs}"
        f"N{us}202001518{us}홍길동{us}0000077{us}10{us}140{us}4.24{us}8{us}박문주{rs}"
    )

    captured_questions = []

    async def fake_stream_execute(params, *args, **kwargs):
        captured_questions.append(params.get("question", ""))
        yield ("컴퓨터공학부 2020학번 졸업요건 안내입니다.", False, "컴퓨터공학부 2020학번 졸업요건 안내입니다.", [])
        yield (
            "",
            True,
            "컴퓨터공학부 2020학번 졸업요건 안내입니다.",
            [{"title": "컴퓨터공학부 졸업요건", "url": "https://www.inu.ac.kr/grad"}],
        )

    callback_payload = {
        "action_id": "act_portal_get_academic_record_grad",
        "session_id": "session_grad_chain_1",
        "success": True,
        "original_message": "내 졸업요건 알려줘",
        "client": "INTIP",
        "data": {
            "actionId": "PORTAL_GET_ACADEMIC_RECORD",
            "ssv": academic_ssv,
            "commonCodes": "",
            "departments": {"0000077": "컴퓨터공학부"},
        },
    }

    with patch.object(inuchat_tool, "stream_execute", side_effect=fake_stream_execute):
        response = client.post("/api/v1/chat/action-callback", json=callback_payload)
        assert response.status_code == 200
        text = response.text
        assert "ACADEMIC_INFO" in text
        assert "컴퓨터공학부 2020학번 졸업요건 안내입니다." in text
        assert "INU_AI_KNOWLEDGE" in text
        assert "DONE" in text

    assert len(captured_questions) == 1
    q_sent = captured_questions[0]
    assert "홍길동" not in q_sent
    assert "202001518" not in q_sent
    assert "2020학번" in q_sent
    assert "컴퓨터공학부" in q_sent
    assert "140학점" in q_sent


def test_academic_card_deduplicates_status_and_change_label():
    """
    Verify _build_academic_card omits duplicate latestEnrollmentChange when it is already
    contained in enrollmentStatus (e.g. '재학(졸업유예)').
    """
    from app.orchestrator.card_synthesizer import CardSynthesizer

    card = CardSynthesizer._build_academic_card(
        {
            "departmentName": "컴퓨터공학부",
            "enrollmentStatus": "재학(졸업유예)",
            "latestEnrollmentChange": "졸업유예",
            "acquiredCredits": "140",
        }
    )
    assert card is not None
    assert card.data["enrollmentStatus"] == "재학(졸업유예)"
    assert card.data["latestEnrollmentChange"] == ""


@pytest.mark.asyncio
async def test_action_callback_semester_grades_ssv_envelope():
    """
    Verify semester grades callback parses DS_SCOR400V and DS_SCOR300V1 into
    grade ListCard and grounds LLM with actual course grades instead of ACADEMIC_INFO.
    """
    rs = "\x1e"
    us = "\x1f"
    sem_ssv = (
        f"SSV:utf-8{rs}"
        f"ErrorCode:int=0{rs}"
        f"Dataset:DS_SCOR400V{rs}"
        f"_RowType_{us}yy:string(10){us}tmGbn:string(10){us}aplyHp:string(10){us}acqHp:string(10){us}avgMrks:string(10){us}sumMrksAvg:string(10){us}totRank:string(10){rs}"
        f"N{us}2026{us}20{us}15{us}15{us}4.35{us}4.24{us}5/80{rs}"
    )
    crs_ssv = (
        f"SSV:utf-8{rs}"
        f"ErrorCode:int=0{rs}"
        f"Dataset:DS_SCOR300V1{rs}"
        f"_RowType_{us}yy:string(10){us}tmGbn:string(10){us}scCd:string(20){us}scNm:string(40){us}hp:string(10){us}mrksGrdGbn:string(10){us}mrks:string(10){us}mrksDipsYn:string(4){rs}"
        f"N{us}2026{us}20{us}CSE401{us}캡스톤디자인{us}3{us}A+{us}4.50{us}0{rs}"
    )

    callback_payload = {
        "action_id": "act_portal_get_semester_grades_abc12345",
        "session_id": "session_grade_1",
        "success": True,
        "original_message": "이번 학기 성적 나왔는지 확인해줘",
        "client": "INTIP",
        "data": {
            "actionId": "act_portal_get_semester_grades_abc12345",
            "yy": "2026",
            "tmGbn": "20",
            "semesterGradesSsv": sem_ssv,
            "courseGradesSsv": crs_ssv,
        },
    }

    captured_messages = []

    with patch("app.orchestrator.engine.llm_client.stream_chat") as mock_stream:
        async def mock_token_gen(messages):
            captured_messages.extend(messages)
            yield "2026년 2학기 성적이 공시되었습니다."

        mock_stream.side_effect = mock_token_gen

        response = client.post("/api/v1/chat/action-callback", json=callback_payload)
        assert response.status_code == 200
        text = response.text
        assert "학기별·과목별 성적 조회 결과" in text
        assert "캡스톤디자인" in text
        assert "ACADEMIC_INFO" not in text
        assert "DONE" in text

    prompt_blob = str(captured_messages)
    assert "캡스톤디자인" in prompt_blob
    assert "A+" in prompt_blob
    assert "성적 조회를 지원하지 않습니다" in prompt_blob


def test_parse_grade_report_precomputes_totals_and_orders_summary_before_courses():
    import json
    from app.core.ssv_parser import parse_grade_report

    rs = "\x1e"
    us = "\x1f"
    sem_rows = [
        ("2022", "10", "18", "18"),
        ("2022", "20", "18", "18"),
        ("2023", "10", "20", "20"),
        ("2023", "20", "18", "18"),
        ("2024", "10", "17", "17"),
        ("2024", "20", "18", "18"),
        ("2025", "10", "20", "20"),
        ("2025", "20", "11", "11"),
        ("", "", "140", "140"),  # 빈 연도/학기 요약 행은 중복 합산하지 않음
    ]
    sem_ssv = (
        f"SSV:utf-8{rs}ErrorCode:int=0{rs}Dataset:DS_SCOR400V{rs}"
        f"_RowType_{us}yy:string(10){us}tmGbn:string(10){us}aplyHp:string(10){us}acqHp:string(10){us}avgMrks:string(10){us}sumMrksAvg:string(10){us}totRank:string(10){rs}"
        + "".join(
            f"N{us}{yy}{us}{tm}{us}{aply}{us}{acq}{us}4.0{us}4.0{us}{rs}"
            for yy, tm, aply, acq in sem_rows
        )
    )
    crs_ssv = (
        f"SSV:utf-8{rs}ErrorCode:int=0{rs}Dataset:DS_SCOR300V1{rs}"
        f"_RowType_{us}yy:string(10){us}tmGbn:string(10){us}scCd:string(20){us}scNm:string(80){us}hp:string(10){us}mrksGrdGbn:string(10){us}mrks:string(10){us}mrksDipsYn:string(4){rs}"
        + "".join(
            f"N{us}2025{us}10{us}CSE{100 + i}{us}전공필수과목테스트이름이매우긴과목_{i}{us}3{us}A0{us}4.0{us}0{rs}"
            for i in range(65)
        )
    )
    credit_ssv = (
        f"SSV:utf-8{rs}ErrorCode:int=0{rs}Dataset:DS_SCOR300V2{rs}"
        f"_RowType_{us}scoTot:string(10){us}scoMj:string(10){us}scoCul:string(10){rs}"
        f"N{us}140{us}72{us}36{rs}"
    )
    grad_ssv = (
        f"SSV:utf-8{rs}ErrorCode:int=0{rs}Dataset:DS_GRDT{rs}"
        f"_RowType_{us}areaNm:string(40){us}reqHp:string(10){us}acqHp:string(10){rs}"
        f"N{us}전공필수{us}24{us}24{rs}"
    )

    parsed = parse_grade_report(
        {
            "yy": "2025",
            "tmGbn": "20",
            "semesterGradesSsv": sem_ssv,
            "courseGradesSsv": crs_ssv,
            "creditSummarySsv": credit_ssv,
            "graduationSsv": grad_ssv,
        }
    )
    assert parsed is not None
    assert parsed["computedTotals"]["semesterCount"] == 8
    assert parsed["computedTotals"]["totalAcquiredCreditsFromSemesters"] == 140
    assert parsed["computedTotals"]["totalAppliedCreditsFromSemesters"] == 140
    assert parsed["computedTotals"]["courseCount"] == 65

    keys = list(parsed.keys())
    assert keys.index("computedTotals") < keys.index("courseGrades")
    assert keys.index("creditSummary") < keys.index("courseGrades")
    assert keys.index("graduationRequirements") < keys.index("courseGrades")
    assert keys.index("semesterGrades") < keys.index("courseGrades")

    truncated = json.dumps(parsed, ensure_ascii=False)[:6000]
    assert '"computedTotals"' in truncated
    assert '"creditSummary"' in truncated
    assert '"graduationRequirements"' in truncated
    assert '"totalAcquiredCreditsFromSemesters": 140' in truncated


def test_parse_grade_report_fractional_credits():
    from app.core.ssv_parser import parse_grade_report

    rs = "\x1e"
    us = "\x1f"
    sem_ssv = (
        f"SSV:utf-8{rs}ErrorCode:int=0{rs}Dataset:DS_SCOR400V{rs}"
        f"_RowType_{us}yy:string(10){us}tmGbn:string(10){us}aplyHp:string(10){us}acqHp:string(10){rs}"
        f"N{us}2024{us}10{us}18.5{us}18.5{rs}"
        f"N{us}2024{us}20{us}17.5{us}17{rs}"
    )
    parsed = parse_grade_report({"semesterGradesSsv": sem_ssv})
    assert parsed is not None
    assert parsed["computedTotals"]["totalAppliedCreditsFromSemesters"] == 36
    assert parsed["computedTotals"]["totalAcquiredCreditsFromSemesters"] == 35.5
