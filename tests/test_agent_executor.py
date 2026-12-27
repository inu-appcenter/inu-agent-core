"""
투명 도메인 도구 실행기(app/agent/executor.py) 불변식 테스트

구 오케스트레이터 잔재(slot_filler 가로채기, 키워드 도구 치환, 학적 프리로드 하이재킹,
시간표 에러 empty 위장, 미실행/오류 시 completed 반환)가 재발하지 않도록 보장한다.
"""
import json
import pytest

from app.agent.executor import execute_agent_domain_tool
from app.llm.schemas import ChatRequest, ClientActionInstruction
from app.rules.catalog import DEFAULT_ACTION_RULES
from app.tools.action_tool import ClientActionTool
from app.tools.base import BaseTool
from app.tools.library import LibrarySeatTool


class _DummyTool(BaseTool):
    def __init__(self, name: str, category: str, result):
        self.name = name
        self.category = category
        self._result = result
        self.calls = []

    def get_schema(self):
        return {
            "type": "function",
            "function": {"name": self.name, "description": "dummy", "parameters": {"type": "object", "properties": {}}},
        }

    async def execute(self, arguments, context):
        self.calls.append(arguments)
        if isinstance(self._result, Exception):
            raise self._result
        return self._result


@pytest.mark.asyncio
async def test_client_action_without_runner_returns_failed_structured_json():
    tool = ClientActionTool(DEFAULT_ACTION_RULES["LIB_GET_MY_SEAT"])
    req = ChatRequest(message="내 좌석 알려줘", client="WEB", client_context={})
    events, summaries = [], []
    async for ev, summary, _raw in execute_agent_domain_tool(tool, {}, req, {}):
        if ev:
            events.append(ev)
        if summary:
            summaries.append(summary)

    assert events[-1].status_state == "failed"
    payload = json.loads(summaries[-1])
    assert payload["ok"] is False
    assert payload["executed"] is False
    assert payload["error"] == "DEVICE_RUNNER_REQUIRED"
    assert payload["auth_required"] is True


@pytest.mark.asyncio
async def test_grade_tool_not_hijacked_by_preloaded_academic_context():
    tool = ClientActionTool(DEFAULT_ACTION_RULES["PORTAL_GET_GRADE_REPORT"])
    req = ChatRequest(
        message="내 학적 정보랑 성적 알려줘",
        client="WEB",
        client_context={
            "hasActionRunner": True,
            "actionRunner": True,
            "academic": {"major": "컴퓨터공학부", "grade": 4},
            "academicDisplay": {"departmentName": "컴퓨터공학부"},
        },
    )
    events = []
    async for ev, _summary, _raw in execute_agent_domain_tool(tool, {}, req, {}):
        if ev:
            events.append(ev)

    actions = [ev.action for ev in events if ev.event_type == "ACTION_REQUIRED"]
    assert len(actions) == 1
    assert isinstance(actions[0], ClientActionInstruction)
    assert actions[0].action_id.startswith("act_portal_get_grade_report_")


@pytest.mark.asyncio
async def test_is_app_portal_timetable_still_dispatches_to_device_runner():
    tool = ClientActionTool(DEFAULT_ACTION_RULES["PORTAL_GET_STUDENT_TIMETABLE"])
    req = ChatRequest(
        message="내 시간표 알려줘",
        client="WEB",
        client_context={"isApp": True, "hasActionRunner": True, "actionRunner": True},
    )
    events = []
    async for ev, _summary, _raw in execute_agent_domain_tool(tool, {}, req, {}):
        if ev:
            events.append(ev)

    assert any(ev.event_type == "ACTION_REQUIRED" for ev in events)


@pytest.mark.asyncio
async def test_server_timetable_error_is_failed_not_empty():
    tool = _DummyTool(
        "api_getTimetable",
        "TIMETABLE",
        {"error": "서버 오류", "status_code": 500},
    )
    req = ChatRequest(message="오늘 시간표 뭐야", client="WEB", client_context={})
    events, summaries = [], []
    async for ev, summary, _raw in execute_agent_domain_tool(tool, {}, req, {}):
        if ev:
            events.append(ev)
        if summary:
            summaries.append(summary)

    assert events[-1].status_state == "failed"
    payload = json.loads(summaries[-1])
    assert payload["ok"] is False
    assert payload["executed"] is False
    assert payload["status_code"] == 500


@pytest.mark.asyncio
async def test_library_seat_keyword_does_not_swap_tool_to_my_seat():
    tool = _DummyTool(
        "library_reading_rooms_status",
        "LIBRARY",
        {"mode": "SEATS", "rooms": [{"id": 1, "name": "제1열람실"}]},
    )
    req = ChatRequest(
        message="열람실 좌석 예약하고 싶어",
        client="WEB",
        client_context={"hasActionRunner": True, "actionRunner": True},
    )
    events = []
    async for ev, _summary, _raw in execute_agent_domain_tool(tool, {"target": "SEATS"}, req, {}):
        if ev:
            events.append(ev)

    assert len(tool.calls) == 1
    assert not any(ev.event_type == "ACTION_REQUIRED" for ev in events)
    assert events[-1].status_state == "completed"


@pytest.mark.asyncio
async def test_library_study_rooms_does_not_return_fake_static_catalog():
    tool = LibrarySeatTool()
    res = await tool.execute({"target": "STUDY_ROOMS"}, {"query": "스터디룸 목록"})
    assert res["ok"] is False
    assert res["executed"] is False
    assert "rooms" not in res
    assert "browser_open" in res["message"]
