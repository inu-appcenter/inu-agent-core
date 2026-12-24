"""discover_tools 동적 도구 편입 및 autonomy_level 승인 정책 단위 테스트."""
from __future__ import annotations

import pytest

from app.agent.control_tools import (
    CONTROL_TOOL_NAMES,
    DISCOVER_TOOLS,
    is_mutation_tool,
    self_settings_change_info,
)
from app.agent.state import AgentTask
from app.agent.tool_execution import _discover_tools
from app.agent.tool_selector import MAX_DOMAIN_TOOLS, select_tools_for_turn
from app.agent.turn_context import build_run_context
from app.tools.agent_self_tools import (
    ManageAgentJobsTool,
    ManageAgentMemoryTool,
    ManageAgentOpenLoopsTool,
    ManageAgentProfileTool,
)
from app.tools.base import BaseTool
from app.tools.registry import tool_registry


class _DummyTool(BaseTool):
    def __init__(self, name: str, description: str, category: str = "MISC"):
        self.name = name
        self.description = description
        self.category = category

    def get_schema(self):
        return {
            "type": "function",
            "function": {"name": self.name, "description": self.description, "parameters": {"type": "object", "properties": {}}},
        }

    async def execute(self, arguments, context):
        return {"ok": True}


class _DummyRetriever:
    is_indexed = True

    async def retrieve(self, query: str, history=None, top_k: int = 12):
        return []


@pytest.mark.asyncio
async def test_discover_tools_pins_and_prioritizes_in_next_turn(monkeypatch):
    special_tool = _DummyTool(
        name="custom_dorm_laundry_status",
        description="생활관 세탁기 건조기 사용 가능 여부를 확인합니다.",
        category="DORM",
    )
    filler_tools = [
        _DummyTool(name=f"filler_tool_{i}", description=f"filler {i}", category="MISC")
        for i in range(MAX_DOMAIN_TOOLS + 5)
    ]
    fake_all = [special_tool] + filler_tools
    fake_map = {t.name: t for t in fake_all}

    monkeypatch.setattr(tool_registry, "list_tools", lambda: fake_all)
    monkeypatch.setattr(tool_registry, "get_tool", lambda n: fake_map.get(n))

    task = AgentTask(client="WEB")
    # pinned_tools에 이미 다른 도구가 많이 들어 있어도 새로 발견한 도구가 최우선되어야 함
    task.pinned_tools = [f"filler_tool_{i}" for i in range(MAX_DOMAIN_TOOLS)]

    result = await _discover_tools(task, {"query": "세탁기 건조기"})
    discovered_names = [d["name"] for d in result["discovered"]]
    assert "custom_dorm_laundry_status" in discovered_names
    assert task.pinned_tools[-1] == "custom_dorm_laundry_status"

    rt = build_run_context("WEB", {}, "아까 말한 그거 확인해줘")
    selected = await select_tools_for_turn(task, rt, retriever=_DummyRetriever())
    selected_names = [t.name for t in selected]
    assert len(selected_names) <= MAX_DOMAIN_TOOLS
    assert "custom_dorm_laundry_status" in selected_names


def test_discover_tools_in_control_tool_names():
    assert DISCOVER_TOOLS in CONTROL_TOOL_NAMES


def test_autonomy_level_normalization():
    assert build_run_context("WEB", {}, "hi").autonomy_level == "confirm_all"
    assert build_run_context("WEB", {"autonomyLevel": "auto_safe"}, "hi").autonomy_level == "auto_safe"
    assert build_run_context("WEB", {"autonomyLevel": "invalid"}, "hi").autonomy_level == "confirm_all"


def test_is_mutation_tool_with_autonomy_level():
    profile_tool = ManageAgentProfileTool()
    memory_tool = ManageAgentMemoryTool()
    loop_tool = ManageAgentOpenLoopsTool()
    job_tool = ManageAgentJobsTool()

    # 읽기 전용은 항상 False
    assert is_mutation_tool(profile_tool, {"action": "GET"}, autonomy_level="confirm_all") is False
    assert is_mutation_tool(memory_tool, {"action": "LIST"}, autonomy_level="confirm_all") is False
    assert is_mutation_tool(loop_tool, {"action": "LIST"}, autonomy_level="confirm_all") is False
    assert is_mutation_tool(job_tool, {"action": "LIST"}, autonomy_level="confirm_all") is False

    # 저위험 자체 변경은 confirm_all에서 True, auto_safe에서 False
    assert is_mutation_tool(profile_tool, {"action": "UPDATE"}, autonomy_level="confirm_all") is True
    assert is_mutation_tool(profile_tool, {"action": "UPDATE"}, autonomy_level="auto_safe") is False
    assert is_mutation_tool(memory_tool, {"action": "ADD"}, autonomy_level="confirm_all") is True
    assert is_mutation_tool(memory_tool, {"action": "ADD"}, autonomy_level="auto_safe") is False
    assert is_mutation_tool(loop_tool, {"action": "UPDATE_STATUS"}, autonomy_level="confirm_all") is True
    assert is_mutation_tool(loop_tool, {"action": "UPDATE_STATUS"}, autonomy_level="auto_safe") is False
    assert is_mutation_tool(job_tool, {"action": "TOGGLE"}, autonomy_level="confirm_all") is True
    assert is_mutation_tool(job_tool, {"action": "TOGGLE"}, autonomy_level="auto_safe") is False

    # 고위험 삭제는 auto_safe에서도 항상 True
    assert is_mutation_tool(memory_tool, {"action": "CLEAR"}, autonomy_level="auto_safe") is True
    assert is_mutation_tool(job_tool, {"action": "DELETE"}, autonomy_level="auto_safe") is True
    assert self_settings_change_info(memory_tool, {"action": "CLEAR"}) == ("장기 기억 전체 삭제", True)
    assert self_settings_change_info(job_tool, {"action": "DELETE"}) == ("예약 작업 삭제", True)
