import asyncio
import json

from app.agent import runtime as runtime_mod
from app.agent.runtime import AgentRuntime, RunContext
from app.llm.schemas import PlanItemPayload
from app.agent.state import AgentTask, PendingInterrupt


def test_apply_action_result_includes_partial_summary_hint_on_error():
    rt_engine = AgentRuntime()
    task = AgentTask(task_id="t1", user_id="u1", client="WEB")
    task.messages.append({"role": "user", "content": "시간표랑 과제 알려줘"})
    task.pending = PendingInterrupt(
        kind="client_action",
        tool_name="action_lms_get_upcoming_assignments",
        tool_call_id="c1",
        payload={"action_id": "LMS_GET_UPCOMING_ASSIGNMENTS", "category": "LMS"},
    )
    ctx = RunContext(client="WEB", client_context={}, exec_context={}, has_action_runner=True, is_app=False)
    events = rt_engine._apply_action_result(task, ctx, False, None, "TIMEOUT", "요청 시간 초과")
    assert events == []
    tool_msg = task.messages[-1]
    data = json.loads(tool_msg["content"])
    assert data["success"] is False
    assert "이미 성공한 다른 조회 결과가 있다면" in data["hint"]


def test_finalize_without_tools_settles_in_progress_plan(monkeypatch):
    async def fake_stream_chat(messages):
        yield "시간표는 확인했고, 과제 조회는 일시 오류로 실패했어요."

    monkeypatch.setattr(runtime_mod.llm_client, "stream_chat", fake_stream_chat)

    rt_engine = AgentRuntime()
    task = AgentTask(task_id="t2", user_id="u1", client="WEB")
    task.messages.append({"role": "user", "content": "시간표랑 과제 알려줘"})
    task.plan = [
        PlanItemPayload(id="1", content="시간표 조회", status="in_progress"),
        PlanItemPayload(id="2", content="과제 조회", status="pending"),
    ]
    ctx = RunContext(client="WEB", client_context={}, exec_context={}, has_action_runner=True, is_app=False)

    async def collect():
        return [ev async for ev in rt_engine._finalize_without_tools(task, ctx, note="마무리")]

    events = asyncio.run(collect())
    plan_events = [e for e in events if e.event_type == "PLAN"]
    assert len(plan_events) == 1
    assert all(p.status != "in_progress" for p in task.plan)
