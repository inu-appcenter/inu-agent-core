import pytest
from app.llm.schemas import ChatRequest
from app.orchestrator.engine import AgentOrchestrator
from app.rules.registry import action_rule_registry
from app.tools.action_tool import ClientActionTool
from app.tools.base import BaseTool
from app.tools.registry import tool_registry


class MockCourseOfferingsTool(BaseTool):
    name = "api_getCourseOfferings"
    description = "Mock course offerings"
    category = "COURSE"

    def __init__(self, items):
        self._items = items

    def get_schema(self):
        return {"type": "function", "function": {"name": self.name, "parameters": {"type": "object", "properties": {}}}}

    async def execute(self, arguments, context):
        return {"data": {"content": self._items}}


@pytest.mark.asyncio
async def test_syllabus_download_resolves_subject_code(monkeypatch):
    rule = action_rule_registry.get_rule("PORTAL_DOWNLOAD_SYLLABUS")
    assert rule is not None
    dl_tool = ClientActionTool(rule)
    mock_course = MockCourseOfferingsTool([
        {
            "subjectNumber": "IAC3001001",
            "courseCode": "IAC3001",
            "courseTitle": "알고리즘",
            "year": 2026,
            "term": "SECOND",
        }
    ])

    orig_get_tool = tool_registry.get_tool

    def fake_get_tool(name):
        if name in ("api_getCourseOfferings", "course"):
            return mock_course
        return orig_get_tool(name)

    monkeypatch.setattr(tool_registry, "get_tool", fake_get_tool)

    orch = AgentOrchestrator()
    req = ChatRequest(
        message="알고리즘 강의계획서 pdf로줘",
        client="INTIP",
        client_context={"isApp": True, "hasActionRunner": True},
    )
    events = []
    async for ev, _summary, _ac, _rag in orch._execute_tool(
        tool=dl_tool,
        tool_args={},
        request=req,
        exec_context={},
        emitted_cards=set(),
        emitted_actions=set(),
        academic_context={},
    ):
        if ev is not None:
            events.append(ev)

    action_events = [e for e in events if e.event_type == "ACTION_REQUIRED"]
    assert len(action_events) == 1
    inst = action_events[0].action
    assert inst.request.params["subjectCode"] == "IAC3001001"
    assert inst.request.params["yy"] == "2026"
    assert inst.request.params["tmGbn"] == "2"
    assert inst.download_metadata["file_name"] == "알고리즘_강의계획서.pdf"


@pytest.mark.asyncio
async def test_syllabus_download_unresolved_does_not_emit_empty_action(monkeypatch):
    rule = action_rule_registry.get_rule("PORTAL_DOWNLOAD_SYLLABUS")
    assert rule is not None
    dl_tool = ClientActionTool(rule)
    mock_course = MockCourseOfferingsTool([])

    orig_get_tool = tool_registry.get_tool

    def fake_get_tool(name):
        if name in ("api_getCourseOfferings", "course"):
            return mock_course
        return orig_get_tool(name)

    monkeypatch.setattr(tool_registry, "get_tool", fake_get_tool)

    orch = AgentOrchestrator()
    req = ChatRequest(
        message="존재하지않는과목 강의계획서 pdf로줘",
        client="INTIP",
        client_context={"isApp": True, "hasActionRunner": True},
    )
    events = []
    summaries = []
    async for ev, summary, _ac, _rag in orch._execute_tool(
        tool=dl_tool,
        tool_args={},
        request=req,
        exec_context={},
        emitted_cards=set(),
        emitted_actions=set(),
        academic_context={},
    ):
        if ev is not None:
            events.append(ev)
        if summary:
            summaries.append(summary)

    assert not any(e.event_type == "ACTION_REQUIRED" for e in events)
    assert any("SYLLABUS_DOWNLOAD_UNRESOLVED" in s for s in summaries)
