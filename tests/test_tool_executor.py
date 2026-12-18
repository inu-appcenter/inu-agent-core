"""
app/orchestrator/executors/dispatcher.py 공유 도구 실행기 단위 테스트
"""
from typing import Any, Dict
import pytest

from app.llm.schemas import ChatRequest
from app.orchestrator.executors.dispatcher import ToolExecutor
from app.tools.base import BaseTool


class _DummyServerTool(BaseTool):
    name = "api_dummy_weather"
    description = "dummy weather"
    category = "WEATHER"

    def get_schema(self) -> Dict[str, Any]:
        return {"type": "object", "properties": {}, "required": []}

    async def execute(self, arguments: Dict[str, Any], context: Dict[str, Any]) -> Any:
        return {"temp": "18", "sky": "맑음"}


@pytest.mark.asyncio
async def test_tool_executor_executes_server_tool_and_emits_card_and_status():
    executor = ToolExecutor()
    req = ChatRequest(message="오늘 날씨 어때?", client="WEB")
    events = []
    summaries = []
    async for res in executor.execute_tool(
        tool=_DummyServerTool(),
        tool_args={},
        request=req,
        exec_context={"client": "WEB"},
        emitted_cards=set(),
        emitted_actions=set(),
    ):
        if res[0]:
            events.append(res[0])
        if res[1]:
            summaries.append(res[1])

    types = [e.event_type for e in events]
    assert "CARD" in types
    assert types[0] == "STATUS"
    assert events[-1].event_type == "STATUS"
    assert events[-1].status_state == "completed"
    assert summaries
