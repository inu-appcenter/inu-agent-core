import asyncio
import json
import time
from types import SimpleNamespace
from unittest.mock import AsyncMock, patch

import pytest

from app.agent.runtime import AgentRuntime, _close_dangling_tool_calls
from app.agent.state import AgentTask, PendingInterrupt
from app.agent.store import agent_task_store
from app.api.v1.streaming import create_sse_response
from app.llm.schemas import AgentStreamEvent, ChatRequest


class _FakeRequest:
    def __init__(self, disconnect_after: float) -> None:
        self._disconnect_at = time.monotonic() + disconnect_after

    async def is_disconnected(self) -> bool:
        return time.monotonic() >= self._disconnect_at


@pytest.mark.asyncio
async def test_create_sse_response_cancels_blocked_generator_on_disconnect():
    closed = False
    started = asyncio.Event()

    async def slow_stream():
        nonlocal closed
        try:
            yield AgentStreamEvent(event_type="STATUS", status_title="조회 중")
            started.set()
            await asyncio.sleep(10)
            yield AgentStreamEvent(event_type="TOKEN", content="late")
        finally:
            closed = True

    req = _FakeRequest(disconnect_after=0.1)
    resp = create_sse_response(slow_stream(), req, log_prefix="[TEST]")

    chunks = []
    t0 = time.monotonic()
    async for chunk in resp.body_iterator:
        chunks.append(chunk)
    elapsed = time.monotonic() - t0

    assert elapsed < 1.5
    assert closed is True
    assert any("조회 중" in c for c in chunks)
    assert not any("late" in c for c in chunks)


def test_close_dangling_tool_calls_fills_missing_responses_only():
    task = AgentTask(client="WEB")
    task.messages = [
        {"role": "user", "content": "시간표랑 성적 알려줘"},
        {
            "role": "assistant",
            "content": None,
            "tool_calls": [
                {"id": "call_1", "type": "function", "function": {"name": "get_timetable", "arguments": "{}"}},
                {"id": "call_2", "type": "function", "function": {"name": "get_grades", "arguments": "{}"}},
            ],
        },
        {"role": "tool", "tool_call_id": "call_1", "name": "get_timetable", "content": "{}"},
    ]

    _close_dangling_tool_calls(task)

    assert len(task.messages) == 4
    last = task.messages[-1]
    assert last["role"] == "tool"
    assert last["tool_call_id"] == "call_2"
    assert last["name"] == "get_grades"
    payload = json.loads(last["content"])
    assert payload["cancelled"] is True

    # 이미 채워진 뒤 재호출해도 중복 추가되지 않음
    _close_dangling_tool_calls(task)
    assert len(task.messages) == 4


def test_close_dangling_tool_calls_noop_without_pending_calls():
    task = AgentTask(client="WEB")
    task.messages = [
        {"role": "user", "content": "안녕"},
        {"role": "assistant", "content": "안녕하세요"},
    ]
    _close_dangling_tool_calls(task)
    assert len(task.messages) == 2


@pytest.mark.asyncio
async def test_runtime_start_cancel_releases_lock_and_closes_tool_calls():
    runtime = AgentRuntime()
    task_id = "cancel_test_task_001"
    await agent_task_store.release_lock(task_id)
    seed_task = AgentTask(task_id=task_id, client="WEB")
    await agent_task_store.save(seed_task)

    entered_loop = asyncio.Event()

    async def fake_run_loop(task: AgentTask, rt):
        task.messages.append({
            "role": "assistant",
            "content": None,
            "tool_calls": [
                {"id": "call_hang", "type": "function", "function": {"name": "search_notices", "arguments": "{}"}}
            ],
        })
        task.pending = PendingInterrupt(
            kind="client_action",
            tool_call_id="call_hang",
            tool_name="search_notices",
            payload={"action_id": "act_1"},
        )
        entered_loop.set()
        yield AgentStreamEvent(event_type="STATUS", status_title="검색 중")
        await asyncio.sleep(10)

    req = ChatRequest(message="공지 찾아줘", session_id=task_id, client="WEB")

    with patch.object(runtime, "_run_loop", side_effect=fake_run_loop):
        gen = runtime.start(req, task_id=task_id)
        events = []
        # 첫 TASK 이벤트와 STATUS 이벤트를 수신한 뒤 sleep 중인 다음 __anext__() 태스크를 cancel한다 (create_sse_response와 동일)
        events.append(await gen.__anext__())
        events.append(await gen.__anext__())
        assert entered_loop.is_set()
        pending_next = asyncio.create_task(gen.__anext__())
        await asyncio.sleep(0.05)
        pending_next.cancel()
        with pytest.raises(asyncio.CancelledError):
            await pending_next
        await gen.aclose()

    loaded = await agent_task_store.load(task_id)
    assert loaded is not None
    assert loaded.pending is None
    assert loaded.status == "failed"
    assert loaded.messages[-1]["role"] == "tool"
    assert loaded.messages[-1]["tool_call_id"] == "call_hang"
    assert json.loads(loaded.messages[-1]["content"])["cancelled"] is True

    # 락이 즉시 해제되어 같은 task_id로 새 요청 가능해야 함
    acquired = await agent_task_store.acquire_lock(task_id)
    assert acquired is True
    await agent_task_store.release_lock(task_id)
