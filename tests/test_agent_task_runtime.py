"""
Agent Task Runtime 핵심 불변식 테스트

LLM은 미리 정한 응답을 순서대로 돌려주는 가짜로 바꾸고,
되묻기 → 답변 → 승인 → 단말기 액션 → 최종 답변, 거절 원장, 계획 정직성, 토큰 정제,
시크릿 마스킹, 경로 기억, UNKNOWN_TOOL 거부 등 핵심 계약을 검증한다.
"""
import asyncio
import json
from typing import Any, Dict, List

import pytest
from fastapi.testclient import TestClient

from app.agent import runtime as runtime_module
from app.agent.output_guard import _TokenSanitizer, parse_leaked_calls
from app.agent.route_memory import route_memory
from app.agent.store import agent_task_store
from app.main import app
from app.tools.base import BaseTool
from app.tools.registry import tool_registry

_ORIG_SELECT_TOOLS = runtime_module.AgentRuntime._select_tools
REAL_SELECT_TOOLS = runtime_module.AgentRuntime._select_tools

client = TestClient(app)
EXT_CTX = {"hasExtension": True}


class FakeLookup(BaseTool):
    """성공하는 읽기 도구. 계획 자동 완료 조건(이번 턴에 성공한 도구)을 만족시키는 데 쓴다."""
    name = "fake_lookup"
    description = "테스트용 조회"

    def __init__(self, result=None):
        self.result = result if result is not None else {"items": ["공지 1"]}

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
        return self.result


def use_fake_lookup(monkeypatch, result=None):
    monkeypatch.setitem(tool_registry._tools, "fake_lookup", FakeLookup(result))


class ScriptedLLM:
    """stream_chat_with_tools 호출마다 스크립트의 다음 응답을 돌려주고, 받은 메시지를 기록한다."""

    def __init__(self, script: List[Dict[str, Any]]):
        self.script = list(script)
        self.calls: List[List[Dict[str, Any]]] = []

    async def stream_chat_with_tools(self, messages, tools=None, tool_choice="auto", temperature=None, **_):
        self.calls.append(json.loads(json.dumps(messages, ensure_ascii=False, default=str)))
        step = self.script.pop(0)
        if step.get("content"):
            yield ("content_chunk", step["content"])
        yield ("done", {
            "content": step.get("content", ""),
            "thought": "",
            "tool_calls": [
                {"id": f"call_{idx}", "type": "function", "function": {"name": n, "arguments": a}}
                for idx, (n, a) in enumerate(step.get("calls", []))
            ],
        })

    async def stream_chat(self, messages, **_):
        self.calls.append(messages)
        yield "요약 답변입니다."


def tool_step(*calls):
    return {"calls": list(calls)}


def answer_step(text):
    return {"content": text}


@pytest.fixture(autouse=True)
def setup_runtime(monkeypatch):
    if not tool_registry.get_tool("action_lib_renew_seat"):
        tool_registry.register_client_action_rules()

    async def no_retrieval(self, task, rt):
        return []

    monkeypatch.setattr(runtime_module.AgentRuntime, "_select_tools", no_retrieval)

    agent_task_store._redis_unavailable = True
    agent_task_store._memory.clear()
    agent_task_store._memory_locks.clear()


def use_llm(monkeypatch, script):
    llm = ScriptedLLM(script)
    monkeypatch.setattr(runtime_module.llm_client, "stream_chat_with_tools", llm.stream_chat_with_tools)
    monkeypatch.setattr(runtime_module.llm_client, "stream_chat", llm.stream_chat)
    return llm


def sse_events(resp) -> List[Dict[str, Any]]:
    assert resp.status_code == 200
    return [json.loads(line[6:]) for line in resp.text.splitlines() if line.startswith("data: ")]


def of_type(events, t):
    return [e for e in events if e["event_type"] == t]


def task_status(events):
    return of_type(events, "TASK")[-1]["task_status"]


def start(message, task_id=None, ctx=None):
    body = {"message": message, "client": "WEB", "clientContext": ctx or EXT_CTX}
    if task_id:
        body["taskId"] = task_id
    return sse_events(client.post("/api/v1/agent/stream", json=body))


def resume(task_id, kind, ctx=None, **fields):
    body = {"taskId": task_id, "kind": kind, "client": "WEB", "clientContext": ctx or EXT_CTX, **fields}
    return sse_events(client.post("/api/v1/agent/resume", json=body))


RENEW_ARGS = {"seatCharge": 12345}


def test_ask_user_pauses_and_resumes_with_answer(monkeypatch):
    llm = use_llm(monkeypatch, [
        tool_step(("ask_user", {"question": "어느 열람실로 연장할까요?", "options": ["제1열람실", "제2열람실"]})),
        answer_step("제1열람실로 확인했습니다."),
    ])
    ev1 = start("좌석 연장해줘")
    assert task_status(ev1) == "awaiting_user"
    tid = of_type(ev1, "TASK")[-1]["task_id"]
    assert of_type(ev1, "ASK_USER")[0]["ask"]["options"] == ["제1열람실", "제2열람실"]

    ev2 = resume(tid, "user_input", answer="제1열람실")
    assert task_status(ev2) == "completed"
    assert "제1열람실" in "".join(e.get("content", "") for e in of_type(ev2, "TOKEN"))
    assert len(llm.calls) == 2


def test_chat_message_while_awaiting_user_counts_as_answer(monkeypatch):
    use_llm(monkeypatch, [
        tool_step(("ask_user", {"question": "시간을 알려주세요."})),
        answer_step("오후 2시로 확인했습니다."),
    ])
    ev1 = start("예약해줘")
    assert task_status(ev1) == "awaiting_user"
    tid = of_type(ev1, "TASK")[-1]["task_id"]

    ev2 = start("오후 2시", task_id=tid)
    assert task_status(ev2) == "completed"


def test_mutation_tool_is_converted_to_confirmation(monkeypatch):
    use_llm(monkeypatch, [
        tool_step(("action_lib_renew_seat", RENEW_ARGS)),
        answer_step("취소했습니다."),
    ])
    ev1 = start("좌석 연장해줘")
    assert task_status(ev1) == "awaiting_confirmation"
    confirm = of_type(ev1, "CONFIRM_REQUIRED")[0]["confirmation"]
    assert confirm["title"]
    assert of_type(ev1, "ACTION_REQUIRED") == []


def test_confirm_then_client_action_then_final_answer(monkeypatch):
    use_llm(monkeypatch, [
        tool_step(("action_lib_renew_seat", RENEW_ARGS)),
        answer_step("좌석 연장이 완료되었어요."),
    ])
    ev1 = start("내 열람실 좌석 연장해줘")
    assert task_status(ev1) == "awaiting_confirmation"
    tid = of_type(ev1, "TASK")[-1]["task_id"]

    ev2 = resume(tid, "confirmation", approved=True)
    assert task_status(ev2) == "awaiting_action"
    act = of_type(ev2, "ACTION_REQUIRED")[0]["action"]
    assert act["user_confirmed"] is True
    assert act["request"]["body"]["seatCharge"] == 12345

    ev3 = resume(tid, "client_action", action_id=act["action_id"], success=True, data={"success": True})
    assert task_status(ev3) == "completed"
    assert "완료" in "".join(e.get("content", "") for e in of_type(ev3, "TOKEN"))


def test_device_only_mutation_without_device_shows_no_card(monkeypatch):
    use_llm(monkeypatch, [
        tool_step(("action_lib_renew_seat", RENEW_ARGS)),
        answer_step("확장 프로그램이나 앱 연동이 필요해요."),
    ])
    ev = start("좌석 연장해줘", ctx={"hasExtension": False, "isApp": False})
    assert task_status(ev) == "completed"
    assert of_type(ev, "CONFIRM_REQUIRED") == []
    assert of_type(ev, "ACTION_REQUIRED") == []


def test_rejected_confirmation_does_not_dispatch(monkeypatch):
    use_llm(monkeypatch, [
        tool_step(("action_lib_renew_seat", RENEW_ARGS)),
        answer_step("연장을 취소했어요. 실행하지 않았습니다."),
    ])
    ev1 = start("좌석 연장해줘")
    tid = of_type(ev1, "TASK")[-1]["task_id"]
    ev2 = resume(tid, "confirmation", approved=False)
    assert task_status(ev2) == "completed"
    assert of_type(ev2, "ACTION_REQUIRED") == []
    assert "취소" in "".join(e.get("content", "") for e in of_type(ev2, "TOKEN"))


def test_unknown_request_confirmation_does_not_guess_tool(monkeypatch):
    llm = use_llm(monkeypatch, [
        tool_step(("request_confirmation", {
            "tool_name": "action_nonexistent_magic_reserve",
            "title": "스터디룸 예약",
            "summary": "가짜 도구 호출",
            "tool_arguments": {"roomId": 9},
        })),
        answer_step("대신 처리할 수 없어요."),
    ])
    ev = start("아무거나 예약해줘")
    assert task_status(ev) == "completed"
    assert of_type(ev, "CONFIRM_REQUIRED") == []
    tool_msgs = [m for m in llm.calls[-1] if m.get("role") == "tool"]
    parsed = json.loads(tool_msgs[-1]["content"])
    assert parsed["ok"] is False
    assert parsed["executed"] is False
    assert parsed["error"] == "UNKNOWN_TOOL"


def test_update_plan_emits_plan_and_continues(monkeypatch):
    use_fake_lookup(monkeypatch)
    use_llm(monkeypatch, [
        tool_step(("update_plan", {"items": [{"content": "조회", "status": "in_progress"}]})),
        tool_step(("fake_lookup", {})),
        answer_step("조회를 마쳤어요."),
    ])
    ev = start("공지 조회해줘")
    assert task_status(ev) == "completed"
    plans = of_type(ev, "PLAN")
    assert plans[-1]["plan"][0]["status"] == "completed"


def test_plan_stays_open_when_no_tool_succeeded_this_turn(monkeypatch):
    use_fake_lookup(monkeypatch, result={"ok": False, "executed": False, "error": "FAIL"})
    use_llm(monkeypatch, [
        tool_step(("update_plan", {"items": [{"content": "예약", "status": "in_progress"}]})),
        tool_step(("fake_lookup", {})),
        answer_step("요청을 처리하지 못했어요."),
    ])
    ev = start("예약해줘")
    assert task_status(ev) == "completed"
    plans = of_type(ev, "PLAN")
    assert plans[-1]["plan"][0]["status"] != "completed"


def test_follow_up_message_keeps_server_side_history(monkeypatch):
    llm = use_llm(monkeypatch, [
        answer_step("첫 번째 답변입니다."),
        answer_step("두 번째 답변입니다."),
    ])
    ev1 = start("첫 질문")
    tid = of_type(ev1, "TASK")[-1]["task_id"]
    ev2 = start("후속 질문", task_id=tid)
    assert task_status(ev2) == "completed"
    assert any("첫 질문" in str(m.get("content") or "") for m in llm.calls[1])


def test_resume_with_wrong_kind_is_rejected(monkeypatch):
    use_llm(monkeypatch, [tool_step(("ask_user", {"question": "무엇을 원하세요?"}))])
    ev1 = start("질문")
    tid = of_type(ev1, "TASK")[-1]["task_id"]
    resp = client.post("/api/v1/agent/resume", json={"taskId": tid, "kind": "confirmation", "approved": True})
    events = sse_events(resp)
    assert len(of_type(events, "ERROR")) >= 1


def test_task_secrets_are_not_persisted(monkeypatch):
    use_llm(monkeypatch, [answer_step("확인했어요.")])
    ev = start("안녕", ctx={"hasExtension": True, "authToken": "super-secret-jwt"})
    tid = of_type(ev, "TASK")[-1]["task_id"]
    loaded = asyncio.run(agent_task_store.load(tid))
    assert "super-secret-jwt" not in loaded.model_dump_json()


def test_token_sanitizer_handles_tokens_split_across_chunks():
    s = _TokenSanitizer()
    out = s.feed("안녕<|en") + s.feed("d|>하세요") + s.flush()
    assert out == "안녕하세요"


def test_token_sanitizer_mutes_text_after_a_leaked_call():
    s = _TokenSanitizer()
    out = s.feed("찾아볼게요. call:search_no") + s.feed("tices{query:'장학'}") + s.flush()
    assert out == "찾아볼게요. "


def test_parse_leaked_calls_variants():
    calls, prefix = parse_leaked_calls('확인할게요. call:search_notices{keywords: ["장학금"]}', {"search_notices"})
    assert len(calls) == 1
    assert calls[0]["function"]["name"] == "search_notices"
    assert prefix == "확인할게요."


def test_leaked_template_token_is_hidden_and_the_step_is_retried(monkeypatch):
    use_llm(monkeypatch, [
        answer_step("잠시만요<|tool_call|>"),
        answer_step("정상 답변입니다."),
    ])
    ev = start("질문")
    assert task_status(ev) == "completed"
    text = "".join(e.get("content", "") for e in of_type(ev, "TOKEN"))
    assert "<|tool_call|>" not in text
    assert "정상 답변입니다." in text


def test_eval_requests_do_not_touch_route_memory(monkeypatch):
    use_llm(monkeypatch, [
        tool_step(("search_notices", {"keywords": ["장학"]})),
        answer_step("장학 공지입니다."),
    ])
    body = {"message": "장학 공지 알려줘", "client": "WEB", "clientContext": {"hasExtension": True, "source": "eval"}}
    sse_events(client.post("/api/v1/agent/stream", json=body))
    assert asyncio.run(route_memory.list_all()) == []
