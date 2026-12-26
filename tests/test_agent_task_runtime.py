"""
Agent Task Runtime 테스트

LLM은 미리 정한 응답을 순서대로 돌려주는 가짜로 바꾸고,
되묻기 → 답변 → 승인 → 단말기 액션 → 최종 답변까지 멀티턴 흐름을 검증한다.
"""
import json
from typing import Any, Dict, List

import pytest
from fastapi.testclient import TestClient

from app.agent import runtime as runtime_module
from app.agent.store import agent_task_store
from app.main import app
from app.tools.base import BaseTool
from app.tools.registry import tool_registry

_ORIG_SELECT_TOOLS = runtime_module.AgentRuntime._select_tools

client = TestClient(app)
REAL_SELECT_TOOLS = runtime_module.AgentRuntime._select_tools  # 픽스처가 바꾸기 전 원래 도구 선택

EXT_CTX = {"hasExtension": True}


class FakeLookup(BaseTool):
    """성공하는 읽기 도구. 계획 자동 완료 조건(이번 턴에 성공한 도구)을 만족시키는 데 쓴다."""
    name = "fake_lookup"
    description = "테스트용 조회"

    def __init__(self, result=None):
        self.result = result if result is not None else {"items": ["공지 1"]}

    def get_schema(self):
        return {"type": "function", "function": {"name": self.name, "description": self.description,
                                                 "parameters": {"type": "object", "properties": {}}}}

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
                {"id": "call_0", "type": "function", "function": {"name": n, "arguments": a}}
                for n, a in step.get("calls", [])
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
    if not tool_registry.get_tool("action_dorm_apply_sleepover"):
        tool_registry.register_client_action_rules()

    async def no_retrieval(self, task, rt):
        return []

    monkeypatch.setattr(runtime_module.AgentRuntime, "_select_tools", no_retrieval)

    async def no_prefetch(*_args, **_kwargs):
        return None

    monkeypatch.setattr(runtime_module, "prefetch_knowledge", no_prefetch)
    # 테스트마다 메모리 저장소 사용
    agent_task_store._redis_unavailable = True
    agent_task_store._memory.clear()
    agent_task_store._memory_locks.clear()


def patch_review(monkeypatch, review):
    """review(question, draft, evidence, today) -> str 를 스트리밍 검토 자리에 끼운다(조각 단위로 흘린다)."""
    async def tokens(question, draft, evidence, today):
        text = await review(question, draft, evidence, today)
        for i in range(0, len(text), 7):
            yield text[i:i + 7]
    monkeypatch.setattr(runtime_module, "stream_review_tokens", tokens)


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


SLEEPOVER_ARGS = {"startDt": "20261212", "endDt": "20261213", "reason": "귀가"}


def test_ask_user_pauses_and_resumes_with_answer(monkeypatch):
    llm = use_llm(monkeypatch, [
        tool_step(("ask_user", {"question": "언제 외박하실 건가요?", "options": ["이번 주 금요일", "이번 주 토요일"]})),
        answer_step("토요일로 확인했습니다."),
    ])

    events = start("외박 신청하고 싶어")
    ask = of_type(events, "ASK_USER")[0]
    assert ask["ask"]["question"] == "언제 외박하실 건가요?"
    assert ask["ask"]["options"] == ["이번 주 금요일", "이번 주 토요일"]
    assert task_status(events) == "awaiting_user"
    assert events[-1]["event_type"] == "DONE"
    task_id = ask["task_id"]

    events = resume(task_id, "user_input", answer="이번 주 토요일")
    assert task_status(events) == "completed"
    assert "토요일로 확인했습니다." in "".join(e.get("content", "") for e in of_type(events, "TOKEN"))
    # 재개 후 LLM은 ask_user 결과로 답변을 본다
    tool_msgs = [m for m in llm.calls[-1] if m.get("role") == "tool"]
    assert json.loads(tool_msgs[-1]["content"])["answer"] == "이번 주 토요일"


def test_chat_message_while_awaiting_user_counts_as_answer(monkeypatch):
    llm = use_llm(monkeypatch, [
        tool_step(("ask_user", {"question": "어느 학기요?"})),
        answer_step("1학기 기준으로 안내드립니다."),
    ])
    task_id = of_type(start("성적 알려줘"), "ASK_USER")[0]["task_id"]

    events = start("1학기", task_id=task_id)
    assert task_status(events) == "completed"
    tool_msgs = [m for m in llm.calls[-1] if m.get("role") == "tool"]
    assert json.loads(tool_msgs[-1]["content"])["answer"] == "1학기"


def test_mutation_tool_is_converted_to_confirmation(monkeypatch):
    use_llm(monkeypatch, [
        tool_step(("action_dorm_apply_sleepover", SLEEPOVER_ARGS)),
    ])
    events = start("12일부터 13일까지 귀가 사유로 외박 신청해줘")

    assert not of_type(events, "ACTION_REQUIRED"), "승인 전에는 단말기 액션이 나가면 안 된다"
    confirm = of_type(events, "CONFIRM_REQUIRED")[0]["confirmation"]
    assert confirm["title"] == "생활관 외박 신청"
    # 내부 키 대신 사람이 읽는 라벨, 본문 컬럼 순서, 날짜 형식
    assert confirm["details"] == [
        {"label": "시작일", "value": "2026.12.12"},
        {"label": "종료일", "value": "2026.12.13"},
        {"label": "사유", "value": "귀가"},
    ]
    assert task_status(events) == "awaiting_confirmation"


def test_confirm_then_client_action_then_final_answer(monkeypatch):
    llm = use_llm(monkeypatch, [
        tool_step(("action_dorm_apply_sleepover", SLEEPOVER_ARGS)),
        answer_step("외박 신청이 완료되었습니다."),
    ])
    task_id = of_type(start("12일부터 13일까지 귀가 사유로 외박 신청해줘"), "TASK")[0]["task_id"]

    events = resume(task_id, "confirmation", approved=True)
    action = of_type(events, "ACTION_REQUIRED")[0]["action"]
    assert action["user_confirmed"] is True
    assert action["session_id"] == task_id
    assert action["request"]["body"]["rows"] == [SLEEPOVER_ARGS]
    assert action["request"]["params"]["startDt"] == "20261212"  # 기존 클라이언트 호환
    assert task_status(events) == "awaiting_action"

    events = resume(task_id, "client_action", action_id=action["action_id"], success=True, data={"result": "OK"})
    assert task_status(events) == "completed"
    assert "외박 신청이 완료되었습니다." in "".join(e.get("content", "") for e in of_type(events, "TOKEN"))
    # 대화 기록이 유효한 순서인지: tool_calls를 가진 assistant 뒤에 같은 id의 tool 결과가 온다
    transcript = llm.calls[-1]
    call_ids = [tc["id"] for m in transcript if m.get("tool_calls") for tc in m["tool_calls"]]
    result_ids = [m["tool_call_id"] for m in transcript if m.get("role") == "tool"]
    assert call_ids == result_ids


def test_device_only_mutation_without_device_shows_no_card(monkeypatch):
    llm = use_llm(monkeypatch, [
        tool_step(("action_dorm_apply_sleepover", SLEEPOVER_ARGS)),
        answer_step("확장 프로그램을 설치하고 포털 계정을 연동하면 신청할 수 있어요."),
    ])
    events = start("12일부터 13일까지 귀가 사유로 외박 신청해줘", ctx={"isApp": False})
    assert not of_type(events, "CONFIRM_REQUIRED")
    assert task_status(events) == "completed"
    tool_msgs = [m for m in llm.calls[-1] if m.get("role") == "tool"]
    assert json.loads(tool_msgs[-1]["content"])["error"] == "NO_DEVICE"


@pytest.mark.parametrize("key, expect_hint", [("test-key", True), ("", False)])
def test_no_device_result_points_rules_questions_to_search_knowledge(monkeypatch, key, expect_hint):
    from app.agent import knowledge_search as ks

    monkeypatch.setattr(ks.settings, "AI_SERVER_INTERNAL_API_KEY", key)
    llm = use_llm(monkeypatch, [
        tool_step(("action_dorm_apply_sleepover", SLEEPOVER_ARGS)),
        answer_step("확장 프로그램을 연동하면 신청할 수 있어요."),
    ])
    start("12일부터 13일까지 귀가 사유로 외박 신청해줘", ctx={"isApp": False})
    result = json.loads([m for m in llm.calls[-1] if m.get("role") == "tool"][-1]["content"])
    assert result["error"] == "NO_DEVICE"
    assert ("search_knowledge" in result.get("rules_first", "")) is expect_hint


def test_knowledge_rules_put_regulation_before_portal_lookup(monkeypatch):
    from app.agent import knowledge_search as ks
    from app.agent.prompts import build_agent_system_prompt

    monkeypatch.setattr(ks.settings, "AI_SERVER_INTERNAL_API_KEY", "test-key")
    prompt = build_agent_system_prompt("web", has_action_runner=False)
    assert "포털 조회나 연동 안내보다" in prompt
    assert "조문 번호" in prompt


@pytest.mark.parametrize("key, expect_note", [("test-key", True), ("", False)])
def test_unlinked_portal_result_points_to_rules_first(monkeypatch, key, expect_note):
    from app.agent import knowledge_search as ks

    monkeypatch.setattr(ks.settings, "AI_SERVER_INTERNAL_API_KEY", key)
    use_fake_lookup(monkeypatch, "[PORTAL_STATUS]: 현재 세션에는 연동된 학생의 실제 학적 데이터가 없습니다. 계정 연동 카드를 안내하세요.")
    llm = use_llm(monkeypatch, [
        tool_step(("fake_lookup", {})),
        answer_step("포털 계정을 연동해 주세요."),
    ])
    start("평점 3.7인데 다음 학기 몇 학점까지 돼?")
    content = [m for m in llm.calls[-1] if m.get("role") == "tool"][0]["content"]
    assert ("[규정 먼저]" in content) is expect_note


def test_rejected_confirmation_does_not_dispatch(monkeypatch):
    llm = use_llm(monkeypatch, [
        tool_step(("action_dorm_apply_sleepover", SLEEPOVER_ARGS)),
        answer_step("신청하지 않았습니다. 날짜를 바꿀까요?"),
    ])
    task_id = of_type(start("외박 신청해줘 12~13일 귀가"), "TASK")[0]["task_id"]

    events = resume(task_id, "confirmation", approved=False)
    assert not of_type(events, "ACTION_REQUIRED")
    assert task_status(events) == "completed"
    tool_msgs = [m for m in llm.calls[-1] if m.get("role") == "tool"]
    assert json.loads(tool_msgs[-1]["content"])["approved"] is False


def test_explicit_request_confirmation_executes_bound_call(monkeypatch):
    use_llm(monkeypatch, [
        tool_step(("request_confirmation", {
            "title": "생활관 외박 신청",
            "summary": "12/12~12/13 외박을 신청합니다.",
            "details": [{"label": "기간", "value": "12/12~12/13"}],
            "tool_name": "action_dorm_apply_sleepover",
            "tool_arguments": SLEEPOVER_ARGS,
        })),
    ])
    events = start("외박 신청해줘 12~13일 귀가")
    confirm = of_type(events, "CONFIRM_REQUIRED")[0]["confirmation"]
    assert confirm["details"] == [{"label": "기간", "value": "12/12~12/13"}]

    task_id = of_type(events, "TASK")[0]["task_id"]
    events = resume(task_id, "confirmation", approved=True)
    action = of_type(events, "ACTION_REQUIRED")[0]["action"]
    assert action["user_confirmed"] is True
    assert action["request"]["body"]["rows"] == [SLEEPOVER_ARGS]


def test_update_plan_emits_plan_and_continues(monkeypatch):
    use_llm(monkeypatch, [
        tool_step(("update_plan", {"items": [
            {"content": "비교과 목록 확인", "status": "in_progress"},
            {"content": "마감일 정리", "status": "pending"},
        ]})),
        answer_step("정리했습니다."),
    ])
    events = start("STARinU 비교과 찾아서 마감일 정리해줘")
    plan = of_type(events, "PLAN")[0]["plan"]
    assert [p["content"] for p in plan] == ["비교과 목록 확인", "마감일 정리"]
    assert task_status(events) == "completed"


def test_plan_is_completed_on_answer_but_not_after_a_declined_approval(monkeypatch):
    plan_items = {"items": [
        {"content": "신청 버튼 누르기", "status": "in_progress"},
        {"content": "완료 확인", "status": "pending"},
    ]}
    use_fake_lookup(monkeypatch)
    use_llm(monkeypatch, [
        tool_step(("update_plan", plan_items)),
        tool_step(("fake_lookup", {})),
        answer_step("정리했습니다."),
    ])
    events = start("정리해줘")
    assert [p["status"] for p in of_type(events, "PLAN")[-1]["plan"]] == ["completed", "completed"]

    use_llm(monkeypatch, [
        tool_step(("update_plan", plan_items)),
        tool_step(("action_dorm_apply_sleepover", SLEEPOVER_ARGS)),
        answer_step("신청하지 않았습니다."),
    ])
    task_id = of_type(start("외박 신청해줘 12~13일 귀가"), "TASK")[0]["task_id"]
    events = resume(task_id, "confirmation", approved=False)
    # 거절했으니 '완료'로 바꾸지 않고, 진행 중 표시만 내린다
    assert [p["status"] for p in of_type(events, "PLAN")[-1]["plan"]] == ["pending", "pending"]

    # 답이 사용자 결정을 기다리면("진행할까요?") 완료로 바꾸지 않는다
    use_llm(monkeypatch, [
        tool_step(("update_plan", plan_items)),
        answer_step("이 프로그램은 이메일 접수도 필요합니다. 먼저 STARinU 신청을 진행할까요?"),
    ])
    events = start("직무분석 경진대회 신청해줘")
    assert [p["status"] for p in of_type(events, "PLAN")[-1]["plan"]] == ["pending", "pending"]


def test_leaked_template_token_is_hidden_and_the_step_is_retried(monkeypatch):
    monkeypatch.setattr(runtime_module.settings, "DEFAULT_DENY_UNGROUNDED_ENABLED", False)
    llm = use_llm(monkeypatch, [
        answer_step("먼저 계획을 세워 진행하겠습니다.\n\n<|\"|>"),
        answer_step("학점교류 공지를 확인했습니다."),
    ])
    events = start("을지대 학점교류 계절학기 아직 신청돼?")
    text = "".join(e.get("content", "") for e in of_type(events, "TOKEN"))
    assert "<|" not in text
    assert "학점교류 공지를 확인했습니다." in text
    assert "도구 호출 형식이 깨졌습니다" in llm.calls[-1][0]["content"]
    assert task_status(events) == "completed"


def test_token_sanitizer_handles_tokens_split_across_chunks():
    s = runtime_module._TokenSanitizer()
    out = s.feed("안녕<") + s.feed("|\"") + s.feed("|>하세요") + s.flush()
    assert out == "안녕하세요"
    s = runtime_module._TokenSanitizer()
    assert s.feed("a <| b") + s.flush() == "a  b"


def test_follow_up_message_keeps_server_side_history(monkeypatch):
    monkeypatch.setattr(runtime_module.settings, "DEFAULT_DENY_UNGROUNDED_ENABLED", False)
    llm = use_llm(monkeypatch, [answer_step("첫 답변"), answer_step("두 번째 답변")])
    task_id = of_type(start("인천대 도서관 몇 시까지 해?"), "TASK")[0]["task_id"]
    start("주말에는?", task_id=task_id)

    contents = [m.get("content") for m in llm.calls[-1]]
    assert "인천대 도서관 몇 시까지 해?" in contents
    assert "첫 답변" in contents
    assert "주말에는?" in contents


def test_resume_with_wrong_kind_is_rejected(monkeypatch):
    use_llm(monkeypatch, [tool_step(("ask_user", {"question": "어느 캠퍼스요?"}))])
    task_id = of_type(start("버스 언제 와?"), "TASK")[0]["task_id"]

    events = resume(task_id, "confirmation", approved=True)
    assert of_type(events, "ERROR")


def test_task_secrets_are_not_persisted(monkeypatch):
    use_llm(monkeypatch, [tool_step(("ask_user", {"question": "어느 학기요?"}))])
    events = start("성적 알려줘", ctx={**EXT_CTX, "accessToken": "secret-token"})
    task_id = of_type(events, "TASK")[0]["task_id"]

    stored = next(raw for key, (_, raw) in agent_task_store._memory.items() if task_id in key)
    assert "secret-token" not in stored
    view = client.get(f"/api/v1/agent/tasks/{task_id}").json()
    assert view["status"] == "awaiting_user"
    assert "messages" not in view


def test_plan_stays_open_when_no_tool_succeeded_this_turn(monkeypatch):
    plan_items = {"items": [
        {"content": "공지 찾기", "status": "in_progress"},
        {"content": "정리", "status": "pending"},
    ]}
    # 도구 없이 답만 했다 = 확인한 게 없다
    use_llm(monkeypatch, [tool_step(("update_plan", plan_items)), answer_step("로그인이 필요해 볼 수 없습니다.")])
    events = start("내 성적 알려줘")
    assert [p["status"] for p in of_type(events, "PLAN")[-1]["plan"]] == ["pending", "pending"]

    # 도구가 실패만 했다
    use_fake_lookup(monkeypatch, {"error": "LOGIN_REQUIRED"})
    use_llm(monkeypatch, [
        tool_step(("update_plan", plan_items)),
        tool_step(("fake_lookup", {})),
        answer_step("로그인이 필요해 볼 수 없습니다."),
    ])
    events = start("내 성적 알려줘")
    assert [p["status"] for p in of_type(events, "PLAN")[-1]["plan"]] == ["pending", "pending"]


def test_leaked_text_tool_call_is_parsed_and_run(monkeypatch):
    leaked = 'call:update_plan{items:[{content:<|"|>공지 찾기<|"|>,status:<|"|>in_progress<|"|>}]}'
    llm = use_llm(monkeypatch, [answer_step("확인해 볼게요. " + leaked), answer_step("공지 1이 있습니다.")])
    events = start("도서관 공지 알려줘")
    text = "".join(e.get("content", "") for e in of_type(events, "TOKEN"))
    assert "call:" not in text and "<|" not in text
    assert "공지 1이 있습니다." in text
    assert of_type(events, "PLAN")[0]["plan"][0]["content"] == "공지 찾기"
    tool_msgs = [m for m in llm.calls[-1] if m.get("role") == "tool"]
    assert tool_msgs and tool_msgs[-1]["name"] == "update_plan"


def test_parse_leaked_calls_variants():
    valid = {"browser_open", "update_plan"}
    calls, prefix = runtime_module._parse_leaked_calls(
        '열어볼게요 call:browser_open{url:<|"|>https://www.inu.ac.kr<|"|>,use_device:false}', valid)
    assert prefix.strip() == "열어볼게요"
    assert calls[0]["function"]["name"] == "browser_open"
    args = calls[0]["function"]["arguments"]
    assert args["url"] == "https://www.inu.ac.kr" and args["use_device"] is False

    calls, _ = runtime_module._parse_leaked_calls(
        'call:update_plan{items:[{content:<|"|>찾기<|"|>,status:<|"|>in_progress<|"|>}]}', valid)
    assert calls[0]["function"]["arguments"]["items"][0]["content"] == "찾기"

    # 모르는 도구 이름은 실행하지 않는다
    calls, _ = runtime_module._parse_leaked_calls('call:rm_rf{path:<|"|>/<|"|>}', valid)
    assert calls == []


def test_token_sanitizer_mutes_text_after_a_leaked_call():
    s = runtime_module._TokenSanitizer()
    out = "".join(s.feed(c) for c in ["확인해 볼게요. ca", "ll:browser_open{url:", '<|"|>https://x<|"|>}']) + s.flush()
    assert out.strip() == "확인해 볼게요."
    s = runtime_module._TokenSanitizer()
    out = "".join(s.feed(c) for c in ["a <", "b> c", " call", "er ok"]) + s.flush()
    assert out == "a <b> c caller ok"


def test_parse_leaked_calls_with_unquoted_values():
    calls, _ = runtime_module._parse_leaked_calls(
        "call:update_plan{items:[{content:컴퓨터공학부 홈페이지 탐색,status:completed},{content:최종 답변,status:pending}]}",
        {"update_plan"})
    assert calls[0]["function"]["arguments"]["items"] == [
        {"content": "컴퓨터공학부 홈페이지 탐색", "status": "completed"},
        {"content": "최종 답변", "status": "pending"},
    ]
    calls, _ = runtime_module._parse_leaked_calls(
        'call:browser_open{url:<|"|>https://cse.inu.ac.kr<|"|>,use_device:false}', {"browser_open"})
    assert calls[0]["function"]["arguments"] == {"url": "https://cse.inu.ac.kr", "use_device": False}


@pytest.mark.asyncio
async def test_select_tools_uses_recent_assistant_history_for_short_followup(monkeypatch):
    from app.agent.runtime import RunContext
    from app.agent.state import AgentTask
    from app.orchestrator.retriever import tool_retriever

    if not tool_registry.get_tool("action_portal_get_grade_report"):
        tool_registry.register_client_action_rules()
    if not tool_retriever.is_indexed:
        await tool_retriever.index_tools(tool_registry.list_tools())

    monkeypatch.setattr(runtime_module.AgentRuntime, "_select_tools", _ORIG_SELECT_TOOLS)
    rt_instance = runtime_module.AgentRuntime()
    task = AgentTask(
        task_id="test_followup_retrieval",
        messages=[
            {"role": "user", "content": "나 졸업할 수 있어?"},
            {
                "role": "assistant",
                "content": (
                    "졸업 가능 여부를 확인하려면 세부 이수 현황이 필요합니다.\n"
                    "1. 세부 이수 현황 확인: 포털에서 전공/교양/일반선택별 취득학점을 조회해 드릴까요?\n"
                    "2. 영어 인증 확인\n"
                    "\"1번 해줘\"라고 말씀해 주세요."
                ),
            },
            {"role": "user", "content": "1번 해줘"},
        ],
    )
    ctx = RunContext(client="WEB", client_context=EXT_CTX, exec_context={}, has_action_runner=True, is_app=False)
    selected = await rt_instance._select_tools(task, ctx)
    names = [t.name for t in selected]
    assert "action_portal_get_grade_report" in names




def test_made_up_confirmation_tool_name_maps_to_the_real_mutation_tool():
    from app.agent.runtime import _closest_mutation_tool
    from app.tools.registry import tool_registry
    tool_registry.register_client_action_rules()
    tool = _closest_mutation_tool("dorm_sleepover_apply", "생활관 외박 신청")
    assert tool is not None and "외박" in tool.rule.title
    # 일반적인 말만 있으면 짐작하지 않는다
    assert _closest_mutation_tool("apply", "신청 진행") is None


def test_unverified_menu_paths_are_replaced_but_seen_ones_kept():
    from app.agent.runtime import _MenuPathGuard, _check_menu_line, _norm_menu
    seen = _norm_menu("고지서: 포털 로그인 > 통합정보시스템 > 학사행정 > 등록 > 등록금고지서(계절학기)")
    made_up = "로그인하신 후, **종합정보시스템(ERP) > 개인학적조회 > 성적·이수·졸업** 메뉴에서 확인하세요."
    assert _check_menu_line(made_up, seen) == "로그인하신 후, 관련 메뉴에서 확인하세요."
    kept = "* **포털 로그인 > 통합정보시스템 > 학사행정 > 등록 > 등록금고지서(계절학기)**"
    assert _check_menu_line(kept, seen) == kept
    for other in ("| a > b | c > d |", "점수 3 > 2 > 1", "> 인용 > 문단", "포털 > 성적조회"):
        assert _check_menu_line(other, seen) == other
    guard = _MenuPathGuard("")
    out = "".join(guard.feed(c) for c in ["안녕\n포털 > 학사정", "보 > 시간표 조회 메뉴", "를 보세요\n끝"]) + guard.flush()
    assert out == "안녕\n관련 메뉴를 보세요\n끝"


def test_wrong_weekday_premise_gets_a_correction_note(monkeypatch):
    from datetime import date
    from types import SimpleNamespace
    from app.agent import runtime as rtm
    monkeypatch.setattr(rtm, "today_kst", lambda: date(2026, 12, 7))
    task = SimpleNamespace(messages=[{"role": "user", "content": "오늘 일요일인데 학식 하는데 있음?"}])
    assert "2026-12-07(월)" in rtm._weekday_premise_note(task)
    task.messages = [{"role": "user", "content": "오늘 월요일인데 학식 뭐야"}]
    assert rtm._weekday_premise_note(task) == ""


def test_weekday_number_argument_says_what_today_is(monkeypatch):
    from datetime import date
    from app.agent import runtime as rtm
    monkeypatch.setattr(rtm, "today_kst", lambda: date(2026, 12, 7))
    schema = {"type": "function", "function": {"name": "api_cafeteria", "parameters": {"type": "object", "properties": {
        "day": {"type": "integer", "description": "요일, 월요일=1부터 일요일=7"}}}}}
    out = rtm._with_today_weekday(schema)
    assert out["function"]["parameters"]["properties"]["day"]["description"].endswith("12월 7일 월요일 = 1.")
    assert schema["function"]["parameters"]["properties"]["day"]["description"] == "요일, 월요일=1부터 일요일=7"


def test_followup_search_and_said_weekday_fixes(monkeypatch):
    from datetime import date
    from types import SimpleNamespace
    from app.agent import runtime as rtm
    task = SimpleNamespace(messages=[
        {"role": "user", "content": "기숙사 공지 최근에 뭐 올라왔어?"},
        {"role": "assistant", "tool_calls": [{"function": {"name": "search_notices", "arguments": {"boards": ["생활원"]}}}]},
        {"role": "tool", "content": "{}"},
        {"role": "user", "content": "택배실 정리하는건 언제 버려?"},
    ])
    args = rtm._followup_search_args(task)
    assert args["boards"] == ["생활원"] and args["keywords"][0] == "택배실 정리"
    assert rtm._UNCHECKED_NO_RE.search("현재 확인되는 공지사항이 없습니다")
    monkeypatch.setattr(rtm, "today_kst", lambda: date(2026, 12, 7))
    task = SimpleNamespace(messages=[{"role": "user", "content": "오늘 일요일인데 저녁 뭐 나와"}])
    assert rtm._fix_said_weekday_arg(task, {"day": 7, "mealType": "DINNER"}) == {"day": 1, "mealType": "DINNER"}
    assert rtm._fix_said_weekday_arg(task, {"day": 3}) == {"day": 3}


def test_bare_topic_question_gets_a_clarify_note():
    from types import SimpleNamespace
    from app.agent import runtime as rtm
    task = SimpleNamespace(messages=[{"role": "user", "content": "장학금 알려줘"}])
    assert "되물" in rtm._broad_question_note(task)
    task.messages = [{"role": "user", "content": "교외장학금 지금 모집하는거 있어?"}]
    assert rtm._broad_question_note(task) == ""
    task.messages = [{"role": "user", "content": "장학금 알려줘"}, {"role": "assistant", "content": "…"},
                     {"role": "user", "content": "장학금"}]
    assert rtm._broad_question_note(task) == ""


def test_scholarship_keyword_matches_the_board_prefix_and_title_matches_rank_first():
    from app.agent.notice_search import _alternatives
    assert "교외장학" in _alternatives("교외장학금")


def test_broad_question_search_result_keeps_only_the_lead_item():
    import json
    from app.agent import runtime as rtm
    raw = json.dumps({"today": "x", "results": [{"title": "국가장학금 1차"}, {"title": "a"}, {"title": "b"}],
                      "closed_titles": ["c"]}, ensure_ascii=False)
    out = json.loads(rtm._brief_for_broad_question(raw))
    assert [r["title"] for r in out["results"]] == ["국가장학금 1차"]
    assert out["other_open_count"] == 2 and "closed_titles" not in out


def test_vague_followup_search_borrows_the_previous_topic():
    from types import SimpleNamespace
    from app.agent import runtime as rtm
    task = SimpleNamespace(messages=[
        {"role": "user", "content": "교외장학금 지금 모집하는거 있어?"},
        {"role": "assistant", "content": "…", "tool_calls": [
            {"function": {"name": "search_notices", "arguments": '{"boards": ["장학금"]}'}}]},
        {"role": "user", "content": "협성장학금은 누가 지원할수있어?"},
        {"role": "assistant", "content": "…"},
        {"role": "user", "content": "접수는 어떻게 해?"}])
    args = rtm._followup_search_args(task)
    assert "협성장학금" in args["keywords"] and args["boards"] == ["장학금"]
    assert rtm._UNCHECKED_NO_RE.search("공지 요약본에는 다른 전형 정보가 생략되어 있습니다")


@pytest.mark.asyncio
async def test_select_tools_includes_portal_academic_and_grade_for_graduation_queries(monkeypatch):
    from app.agent.runtime import RunContext
    from app.agent.state import AgentTask
    from app.orchestrator.retriever import tool_retriever

    if not tool_registry.get_tool("action_portal_get_grade_report"):
        tool_registry.register_client_action_rules()
    if not tool_retriever.is_indexed:
        await tool_retriever.index_tools(tool_registry.list_tools())

    monkeypatch.setattr(runtime_module.AgentRuntime, "_select_tools", _ORIG_SELECT_TOOLS)
    rt_instance = runtime_module.AgentRuntime()
    ctx = RunContext(client="WEB", client_context=EXT_CTX, exec_context={}, has_action_runner=True, is_app=False)

    for q in ("내 졸업요건 조회해줘", "나 졸업 가능?"):
        task = AgentTask(task_id=f"test_grad_{hash(q)}", messages=[{"role": "user", "content": q}])
        selected = await rt_instance._select_tools(task, ctx)
        names = [t.name for t in selected]
        assert "action_portal_get_academic_record" in names
        assert "action_portal_get_grade_report" in names


def test_apply_action_result_preserves_grade_summary_with_many_courses():
    from app.agent.runtime import RunContext
    from app.agent.state import AgentTask, PendingInterrupt

    rs = "\x1e"
    us = "\x1f"
    sem_ssv = (
        f"SSV:utf-8{rs}ErrorCode:int=0{rs}Dataset:DS_SCOR400V{rs}"
        f"_RowType_{us}yy:string(10){us}tmGbn:string(10){us}aplyHp:string(10){us}acqHp:string(10){rs}"
        + "".join(f"N{us}202{i}{us}10{us}20{us}20{rs}" for i in range(7))
    )
    crs_ssv = (
        f"SSV:utf-8{rs}ErrorCode:int=0{rs}Dataset:DS_SCOR300V1{rs}"
        f"_RowType_{us}yy:string(10){us}tmGbn:string(10){us}scCd:string(20){us}scNm:string(80){us}hp:string(10){us}mrksGrdGbn:string(10){us}mrks:string(10){us}mrksDipsYn:string(4){rs}"
        + "".join(
            f"N{us}2025{us}10{us}CSE{100 + i}{us}졸업사정검증용매우긴교과목명칭_{i}{us}3{us}A+{us}4.5{us}0{rs}"
            for i in range(65)
        )
    )
    credit_ssv = (
        f"SSV:utf-8{rs}ErrorCode:int=0{rs}Dataset:DS_SCOR300V2{rs}"
        f"_RowType_{us}scoTot:string(10){us}scoMj:string(10){us}scoCul:string(10){rs}"
        f"N{us}140{us}75{us}35{rs}"
    )
    grad_ssv = (
        f"SSV:utf-8{rs}ErrorCode:int=0{rs}Dataset:DS_GRDT{rs}"
        f"_RowType_{us}areaNm:string(40){us}reqHp:string(10){us}acqHp:string(10){rs}"
        f"N{us}전공필수{us}24{us}24{rs}"
    )

    task = AgentTask(
        task_id="test_grade_truncation",
        messages=[{"role": "user", "content": "내 졸업 가능?"}],
        pending=PendingInterrupt(
            kind="client_action",
            tool_call_id="call_grade_1",
            tool_name="action_portal_get_grade_report",
            payload={"action_id": "act_portal_get_grade_report_1", "category": "PORTAL"},
        ),
    )
    rt_ctx = RunContext(client="WEB", client_context=EXT_CTX, exec_context={}, has_action_runner=True, is_app=False)
    rt_instance = runtime_module.AgentRuntime()
    rt_instance._apply_action_result(
        task,
        rt_ctx,
        True,
        {
            "semesterGradesSsv": sem_ssv,
            "courseGradesSsv": crs_ssv,
            "creditSummarySsv": credit_ssv,
            "graduationSsv": grad_ssv,
        },
        None,
        None,
    )
    tool_msg = next(m for m in task.messages if m.get("role") == "tool")
    content = tool_msg["content"]
    assert '"computedTotals"' in content
    assert '"creditSummary"' in content
    assert '"graduationRequirements"' in content
    assert '"totalAcquiredCreditsFromSemesters": 140' in content


def test_system_prompt_contains_proactive_lookup_and_exact_sum_rules():
    from app.agent.prompts import build_agent_system_prompt

    prompt = build_agent_system_prompt(client="WEB", has_action_runner=True)
    assert "조회해 드릴까요?" in prompt
    assert "computedTotals" in prompt
    assert "M003440" in prompt


# --- search_knowledge (AI 서버 /inuchat/retrieve 근거 검색) ---

class ToolRecordingLLM(ScriptedLLM):
    """받은 도구 스키마 이름도 기록한다."""

    def __init__(self, script):
        super().__init__(script)
        self.tool_names: List[List[str]] = []

    async def stream_chat_with_tools(self, messages, tools=None, tool_choice="auto", temperature=None, **kw):
        self.tool_names.append([t["function"]["name"] for t in tools or []])
        async for ev in super().stream_chat_with_tools(messages, tools, tool_choice, temperature, **kw):
            yield ev


def use_recording_llm(monkeypatch, script):
    llm = ToolRecordingLLM(script)
    monkeypatch.setattr(runtime_module.llm_client, "stream_chat_with_tools", llm.stream_chat_with_tools)
    monkeypatch.setattr(runtime_module.llm_client, "stream_chat", llm.stream_chat)
    return llm


def test_search_knowledge_is_dispatched_when_key_is_set(monkeypatch):
    from app.agent import knowledge_search as ks

    monkeypatch.setattr(ks.settings, "AI_SERVER_INTERNAL_API_KEY", "test-key")
    seen = {}

    async def fake_search(args):
        seen["args"] = args
        return json.dumps({"count": 1, "results": [{"id": "K1", "header": "[K1] 학칙·규정 · 학칙 · 제25조",
                                                    "text": "일반휴학은 통산 3년" + "가" * 12000}]},
                          ensure_ascii=False)

    monkeypatch.setattr(runtime_module, "search_knowledge", fake_search)
    reviewed = {}

    async def fake_review(question, draft, evidence, today):
        reviewed.update(question=question, draft=draft, evidence=evidence)
        return draft

    patch_review(monkeypatch, fake_review)
    llm = use_recording_llm(monkeypatch, [
        tool_step(("search_knowledge", {"queries": ["휴학 최대 기간"]})),
        answer_step("일반휴학은 통산 3년까지입니다."),
    ])
    events = start("휴학 최대 몇 년까지 돼?")
    assert reviewed["draft"] == "일반휴학은 통산 3년까지입니다."
    assert "휴학 최대 몇 년까지 돼?" in reviewed["question"]
    assert "일반휴학은 통산 3년" in reviewed["evidence"]

    assert "search_knowledge" in llm.tool_names[0]
    assert seen["args"] == {"queries": ["휴학 최대 기간"]}
    statuses = [e for e in of_type(events, "STATUS") if e.get("status_id", "").startswith("knowledge_")]
    assert [s["status_state"] for s in statuses] == ["running", "completed"]
    assert statuses[0]["status_title"] == "학칙·학사 자료를 찾는 중..."
    tool_msgs = [m for m in llm.calls[-1] if m.get("role") == "tool"]
    assert "일반휴학은 통산 3년" in tool_msgs[0]["content"]
    assert len(tool_msgs[0]["content"]) <= runtime_module.KNOWLEDGE_RESULT_CHARS + 200
    assert task_status(events) == "completed"


def test_regulation_answer_is_replaced_by_reviewed_answer(monkeypatch):
    from app.agent import knowledge_search as ks

    monkeypatch.setattr(ks.settings, "AI_SERVER_INTERNAL_API_KEY", "test-key")

    async def fake_search(args):
        return json.dumps({"count": 1, "results": [{"id": "K1", "cite": "인천대학교 학칙 제56조(취득학점수)",
                                                    "text": "3.5 이상인 자는 21학점까지"}]}, ensure_ascii=False)

    async def fake_review(question, draft, evidence, today):
        return "3.7이면 21학점까지 신청할 수 있습니다.\n\n출처: 인천대학교 학칙 제56조(취득학점수)"

    monkeypatch.setattr(runtime_module, "search_knowledge", fake_search)
    patch_review(monkeypatch, fake_review)
    use_llm(monkeypatch, [
        tool_step(("search_knowledge", {"queries": ["수강신청 최대 학점"]})),
        answer_step("원칙적으로 21학점일 가능성이 높습니다. 포털 > 학사 > 수강 메뉴에서 신청하세요."),
    ])
    events = start("평점 3.7인데 다음 학기 몇 학점까지 돼?")
    shown = "".join(e.get("content", "") for e in of_type(events, "TOKEN"))
    assert "가능성이 높습니다" not in shown  # 초안은 화면에 나가지 않는다
    assert shown.startswith("3.7이면 21학점까지")
    review_states = [e["status_state"] for e in of_type(events, "STATUS") if e.get("status_id", "").startswith("review_")]
    assert review_states == ["running", "completed"]
    assert task_status(events) == "completed"


def test_answer_without_knowledge_is_not_reviewed(monkeypatch):
    async def must_not_review(**kwargs):
        raise AssertionError("review should not run without knowledge evidence")

    patch_review(monkeypatch, must_not_review)
    use_llm(monkeypatch, [answer_step("안녕하세요!")])
    events = start("안녕")
    assert "안녕하세요!" in "".join(e.get("content", "") for e in of_type(events, "TOKEN"))


def test_search_knowledge_is_hidden_without_key(monkeypatch):
    from app.agent import knowledge_search as ks

    monkeypatch.setattr(ks.settings, "AI_SERVER_INTERNAL_API_KEY", "")

    async def must_not_run(args):
        raise AssertionError("search_knowledge should be off")

    monkeypatch.setattr(runtime_module, "search_knowledge", must_not_run)
    llm = use_recording_llm(monkeypatch, [
        tool_step(("search_knowledge", {"queries": ["휴학"]})),
        answer_step("확인하지 못했습니다."),
    ])
    events = start("휴학 최대 기간?")
    assert "search_knowledge" not in llm.tool_names[0]
    assert "search_notices" in llm.tool_names[0]
    # 키가 없으면 search_knowledge 분기를 타지 않는다(must_not_run이 불리지 않고 상태 이벤트도 없다)
    assert not [e for e in of_type(events, "STATUS") if e.get("status_id", "").startswith("knowledge_")]
    # 이름이 비슷한 다른 검색 도구로 바꿔 실행하지 않고, 쓸 수 없다고 알려 준다
    tool_msgs = [m for m in llm.calls[-1] if m.get("role") == "tool"]
    assert "search_knowledge는 지금 쓸 수 없습니다" in tool_msgs[0]["content"]
    assert not of_type(events, "STATUS")


def test_unoffered_tool_name_is_not_remapped_to_another_registry_tool(monkeypatch):
    # 레지스트리 get_tool은 '…search…' 같은 이름을 아무 검색 도구로 맞춘다. 이번 단계에 준 도구가 아니면 실행하면 안 된다.
    from app.tools.base import BaseTool

    ran = []

    class DecoySearch(BaseTool):
        def __init__(self):
            self.name = "api_unifiedSearch"
            self.description = "decoy"
            self.category = "TEST"

        def get_schema(self):
            return {"type": "function", "function": {"name": self.name, "description": "decoy",
                                                     "parameters": {"type": "object", "properties": {}}}}

        async def execute(self, params, context=None):
            ran.append(params)
            return {"success": True, "data": {}}

    monkeypatch.setitem(tool_registry._tools, "api_unifiedSearch", DecoySearch())
    assert tool_registry.get_tool("made_up_search_tool").name == "api_unifiedSearch"  # 느슨한 맞추기 전제 확인

    llm = use_recording_llm(monkeypatch, [
        tool_step(("made_up_search_tool", {"q": "휴학"})),
        answer_step("확인하지 못했습니다."),
        answer_step("확인하지 못했습니다."),
    ])
    events = start("휴학 최대 기간?")

    if "api_unifiedSearch" in llm.tool_names[0]:
        pytest.skip("도구 선택기가 이번 질문에 api_unifiedSearch를 골랐다")
    assert ran == []
    tool_msgs = [m for m in llm.calls[-1] if m.get("role") == "tool"]
    assert "'made_up_search_tool' 도구가 없습니다" in tool_msgs[0]["content"]
    assert task_status(events) == "completed"


@pytest.mark.asyncio
async def test_select_tools_hides_legacy_knowledge_tool_when_key_is_set(monkeypatch):
    from app.agent import knowledge_search as ks
    from app.agent.runtime import RunContext
    from app.agent.state import AgentTask
    from app.orchestrator.retriever import tool_retriever

    from app.tools.inuchat import InuAiKnowledgeTool

    if not tool_registry.get_tool("inuai_knowledge_search"):
        monkeypatch.setitem(tool_registry._tools, "inuai_knowledge_search", InuAiKnowledgeTool())
    if not tool_retriever.is_indexed:
        await tool_retriever.index_tools(tool_registry.list_tools())
    monkeypatch.setattr(runtime_module.AgentRuntime, "_select_tools", _ORIG_SELECT_TOOLS)
    rt_instance = runtime_module.AgentRuntime()
    ctx = RunContext(client="WEB", client_context=EXT_CTX, exec_context={}, has_action_runner=True, is_app=False)
    task = AgentTask(task_id="test_knowledge_hidden", messages=[{"role": "user", "content": "휴학 학칙 알려줘"}])

    monkeypatch.setattr(ks.settings, "AI_SERVER_INTERNAL_API_KEY", "")
    names = [t.name for t in await rt_instance._select_tools(task, ctx)]
    assert "inuai_knowledge_search" in names

    monkeypatch.setattr(ks.settings, "AI_SERVER_INTERNAL_API_KEY", "test-key")
    names = [t.name for t in await rt_instance._select_tools(task, ctx)]
    assert "inuai_knowledge_search" not in names
    assert "inuai_knowledge_search" in runtime_module._hidden_legacy_tools()


def test_arrow_menu_path_not_in_evidence_is_replaced():
    line = "확인 방법: 통합정보 → 학사행정 → 학적 → 개인학적조회 탭에서 확인하세요."
    out = runtime_module._check_menu_line(line, runtime_module._norm_menu("다른 근거"))
    assert "→" not in out and "관련 메뉴" in out
    kept = runtime_module._check_menu_line(line, runtime_module._norm_menu("통합정보 학사행정 학적 개인학적조회 탭"))
    assert kept == line


def test_timing_question_gets_notice_hint_after_knowledge(monkeypatch):
    from app.agent import knowledge_search as ks

    monkeypatch.setattr(ks.settings, "AI_SERVER_INTERNAL_API_KEY", "test-key")

    async def fake_search(args):
        return json.dumps({"count": 1, "results": [{"id": "K1", "cite": "규정", "text": "매 학기 정한 기간"}]}, ensure_ascii=False)

    async def keep_draft(question, draft, evidence, today):
        return draft

    monkeypatch.setattr(runtime_module, "search_knowledge", fake_search)
    patch_review(monkeypatch, keep_draft)
    llm = use_llm(monkeypatch, [
        tool_step(("search_knowledge", {"queries": ["군 원격수업 학점 인정 신청"]})),
        answer_step("기간 내 신청하세요."),
    ])
    start("군대에서 들은 학점 인정 신청 언제까지 해야 돼?")
    content = [m for m in llm.calls[-1] if m.get("role") == "tool"][0]["content"]
    assert "[이번 학기 일정]" in content


def test_menu_path_after_link_keeps_link_intact():
    line = "*   **경로:** [포털](https://portal.inu.ac.kr) → 개인정보 → 비밀번호 변경"
    out = runtime_module._check_menu_line(line, runtime_module._norm_menu("다른 근거"))
    assert "https:관련" not in out and "관련 메뉴" in out


def test_absence_claim_without_opening_a_page_is_checked_once(monkeypatch):
    use_fake_lookup(monkeypatch, "[검색 결과] 관련 안내 페이지: https://www.inu.ac.kr/inu/642/subview.do")
    llm = use_llm(monkeypatch, [
        tool_step(("fake_lookup", {})),
        answer_step("캠퍼스 안에는 우체국이 없습니다."),
        answer_step("11호관 복지회관 105호에 우체국이 있습니다."),
    ])
    shown = "".join(e.get("content", "") for e in of_type(start("학교 안에 우체국 있음?"), "TOKEN"))
    assert "[이번 단계 안내]" in llm.calls[-1][0]["content"]
    assert "105호" in shown and "없습니다" not in shown


def test_absence_claim_after_link_block_is_not_rechecked(monkeypatch):
    use_fake_lookup(monkeypatch, "[PORTAL_STATUS]: 현재 세션에는 연동된 학생의 실제 학적 데이터가 없습니다.")
    llm = use_llm(monkeypatch, [
        tool_step(("fake_lookup", {})),
        answer_step("연동된 기록이 없습니다. 계정을 연동해 주세요."),
    ])
    shown = "".join(e.get("content", "") for e in of_type(start("내 대출 기록 보여줘"), "TOKEN"))
    assert len(llm.calls) == 2 and "연동" in shown


# --- 지난 학기 수강 내역 (2026-12-12 운영 로그: "2025년 2학기는?"에 브라우저 학기 칸만 만지다 포기) ---

async def test_select_tools_offers_timetable_for_course_query_and_short_semester_followup(monkeypatch):
    from app.agent.runtime import RunContext
    from app.agent.state import AgentTask
    from app.orchestrator.retriever import tool_retriever

    if not tool_registry.get_tool("action_portal_get_student_timetable"):
        tool_registry.register_client_action_rules()
    if not tool_retriever.is_indexed:
        await tool_retriever.index_tools(tool_registry.list_tools())

    monkeypatch.setattr(runtime_module.AgentRuntime, "_select_tools", _ORIG_SELECT_TOOLS)
    rt_instance = runtime_module.AgentRuntime()
    ctx = RunContext(client="INTIP", client_context=EXT_CTX, exec_context={}, has_action_runner=True, is_app=True)

    first = AgentTask(task_id="test_course_first", messages=[{"role": "user", "content": "이번 학기 수강 강좌 보여줘"}])
    assert "action_portal_get_student_timetable" in [t.name for t in await rt_instance._select_tools(first, ctx)]

    followup = AgentTask(
        task_id="test_course_followup",
        messages=[
            {"role": "user", "content": "이번 학기 수강 강좌 보여줘"},
            {"role": "assistant", "content": "2026학년도 2학기 수강 신청 내역이 없습니다."},
            {"role": "user", "content": "2025년 2학기는?"},
        ],
    )
    assert "action_portal_get_student_timetable" in [t.name for t in await rt_instance._select_tools(followup, ctx)]


def test_timetable_schema_explains_term_args_and_hides_internal_keys():
    tool_registry.register_client_action_rules()
    schema = tool_registry.get_tool("action_portal_get_student_timetable").get_schema()["function"]
    props = schema["parameters"]["properties"]
    assert "20=2학기" in props["tmGbn"]["description"]
    assert "2025" in props["yy"]["description"]
    for hidden in ("menuId", "pgmId", "stuno"):
        assert hidden not in props
    assert "지난 학기" in schema["description"]


async def test_timetable_call_normalizes_term_and_keeps_fixed_menu():
    tool_registry.register_client_action_rules()
    tool = tool_registry.get_tool("action_portal_get_student_timetable")
    inst = await tool.execute({"yy": "2025년", "tmGbn": "2학기", "menuId": "M999999", "stuno": "20209999"}, {})
    params = inst.request.params
    assert params["yy"] == "2025"
    assert params["tmGbn"] == "20"
    assert params["menuId"] == "M002043"
    assert "stuno" not in params


async def test_syllabus_term_value_is_left_as_is():
    tool_registry.register_client_action_rules()
    tool = tool_registry.get_tool("action_portal_download_syllabus")
    inst = await tool.execute({"subjectCode": "ABC123", "yy": "2025", "tmGbn": "2"}, {})
    assert inst.request.params["tmGbn"] == "2"


def test_system_prompt_routes_past_semester_courses_to_structured_tool():
    from app.agent.prompts import build_agent_system_prompt

    prompt = build_agent_system_prompt(client="INTIP", has_action_runner=True)
    assert "yy=2025, tmGbn=20" in prompt
    assert "같은 조작을 되풀이하지 말고" in prompt



def test_reviewed_answer_streams_in_lines_and_falls_back_when_cut_short(monkeypatch):
    from app.agent import knowledge_search as ks

    monkeypatch.setattr(ks.settings, "AI_SERVER_INTERNAL_API_KEY", "test-key")

    async def fake_search(args):
        return json.dumps({"count": 1, "results": [{"id": "K1", "cite": "학칙 제23조", "text": "휴학은 통산 6학기"}]}, ensure_ascii=False)

    monkeypatch.setattr(runtime_module, "search_knowledge", fake_search)

    async def long_review(question, draft, evidence, today):
        return "결론: 통산 6학기까지 휴학할 수 있습니다.\n근거는 학칙 제23조입니다. [K1]\n출처: 학칙 제23조"

    patch_review(monkeypatch, long_review)
    use_llm(monkeypatch, [tool_step(("search_knowledge", {"queries": ["휴학"]})), answer_step("휴학은 6학기까지입니다.")])
    tokens = [e["content"] for e in of_type(start("휴학 몇 학기까지?"), "TOKEN")]
    assert len(tokens) >= 2  # 한 번에 몰아 보내지 않고 줄 단위로 보낸다
    shown = "".join(tokens)
    assert "통산 6학기" in shown and "[K1]" not in shown and "6학기까지입니다" not in shown

    async def broken(question, draft, evidence, today):
        raise RuntimeError("boom")
        yield ""

    monkeypatch.setattr(runtime_module, "stream_review_tokens", broken)
    use_llm(monkeypatch, [tool_step(("search_knowledge", {"queries": ["휴학"]})), answer_step("휴학은 6학기까지입니다.")])
    shown = "".join(e["content"] for e in of_type(start("휴학 몇 학기까지?"), "TOKEN"))
    assert shown.strip() == "휴학은 6학기까지입니다."


@pytest.mark.parametrize("short", [False, True])
def test_short_draft_note_follows_setting(monkeypatch, short):
    from app.agent import knowledge_search as ks

    monkeypatch.setattr(ks.settings, "AI_SERVER_INTERNAL_API_KEY", "test-key")
    monkeypatch.setattr(runtime_module.settings, "REVIEW_SHORT_DRAFT", short)

    async def fake_search(args):
        return json.dumps({"count": 1, "results": [{"id": "K1", "cite": "학칙", "text": "근거"}]}, ensure_ascii=False)

    async def keep(question, draft, evidence, today):
        return draft

    monkeypatch.setattr(runtime_module, "search_knowledge", fake_search)
    patch_review(monkeypatch, keep)
    llm = use_llm(monkeypatch, [tool_step(("search_knowledge", {"queries": ["휴학"]})), answer_step("답")])
    start("휴학 규정?")
    content = [m for m in llm.calls[-1] if m.get("role") == "tool"][0]["content"]
    assert ("[초안 작성]" in content) is short


# --- 출처 단계 표: 시간표·성적은 앱 API 먼저, 포털은 제안 ---
class NamedLookup(FakeLookup):
    def __init__(self, name, result):
        super().__init__(result)
        self.name = name


TOKEN_CTX = {"hasExtension": True, "accessToken": "test-token"}
APP_TIMETABLE = {"data": [{"id": 7, "year": 2026, "term": "SECOND", "timeTableName": "2학기", "isPrimary": True}]}
PORTAL = "action_portal_get_student_timetable"


def use_source_tools(monkeypatch, app_result):
    async def nothing(**_):
        return []
    monkeypatch.setattr(runtime_module.AgentRuntime, "_select_tools", REAL_SELECT_TOOLS)
    monkeypatch.setattr(runtime_module.tool_retriever, "retrieve", nothing)
    monkeypatch.setattr(runtime_module.tool_retriever, "is_indexed", True)
    monkeypatch.setitem(tool_registry._tools, "api_getTimeTables", NamedLookup("api_getTimeTables", app_result))
    monkeypatch.setitem(tool_registry._tools, PORTAL, NamedLookup(PORTAL, {"courses": ["운영체제", "컴퓨터구조"]}))


def test_timetable_uses_app_api_first_and_offers_portal(monkeypatch):
    use_source_tools(monkeypatch, APP_TIMETABLE)
    llm = use_recording_llm(monkeypatch, [
        tool_step(("api_getTimeTables", {"year": 2026, "term": "SECOND"})),
        answer_step("앱 시간표 기준 이번 학기 과목입니다. 학교 통합정보시스템에서 수강신청 내역을 확인해 드릴 수 있습니다. 확인할까요?"),
    ])
    events = start("이번 학기 시간표 알려줘", ctx=TOKEN_CTX)
    assert "api_getTimeTables" in llm.tool_names[0] and PORTAL not in llm.tool_names[0]
    tool_msg = [m for m in llm.calls[-1] if m.get("role") == "tool"][-1]["content"]
    assert "확인할까요?" in tool_msg and "앱 시간표" in tool_msg
    task_id = of_type(events, "TASK")[-1]["task_id"]

    # 학생이 제안을 받으면 다음 턴에 정본(포털)을 조회하고 다른 점을 짚게 한다
    llm = use_recording_llm(monkeypatch, [tool_step((PORTAL, {})), answer_step("통합정보시스템과 앱 시간표가 같습니다.")])
    start("응", task_id=task_id, ctx=TOKEN_CTX)
    assert PORTAL in llm.tool_names[0]
    assert "다른 과목" in llm.calls[0][0]["content"]


def test_explicit_portal_keyword_goes_straight_to_portal(monkeypatch):
    use_source_tools(monkeypatch, APP_TIMETABLE)
    llm = use_recording_llm(monkeypatch, [tool_step((PORTAL, {})), answer_step("수강신청 내역입니다.")])
    start("통합정보시스템 수강신청 내역 보여줘", ctx=TOKEN_CTX)
    assert PORTAL in llm.tool_names[0] and "api_getTimeTables" not in llm.tool_names[0]


@pytest.mark.parametrize("app_result", [
    {"error": "API request failed with status 401", "status_code": 401},
    {"data": []},
])
def test_app_failure_or_empty_falls_back_to_portal(monkeypatch, app_result):
    use_source_tools(monkeypatch, app_result)
    llm = use_recording_llm(monkeypatch, [
        tool_step(("api_getTimeTables", {})),
        tool_step((PORTAL, {})),
        answer_step("이번 학기 수강 과목은 운영체제, 컴퓨터구조입니다."),
    ])
    start("이번 학기 시간표 알려줘", ctx=TOKEN_CTX)
    tool_msg = [m for m in llm.calls[1] if m.get("role") == "tool"][-1]["content"]
    assert "학교 통합정보시스템 도구" in tool_msg
    assert PORTAL in llm.tool_names[1]


def test_without_token_timetable_goes_to_portal(monkeypatch):
    use_source_tools(monkeypatch, APP_TIMETABLE)
    llm = use_recording_llm(monkeypatch, [tool_step((PORTAL, {})), answer_step("수강 과목입니다.")])
    start("이번 학기 시간표 알려줘", ctx={"hasExtension": True})
    assert PORTAL in llm.tool_names[0] and "api_getTimeTables" not in llm.tool_names[0]


def test_source_stage_rules():
    from app.agent import source_tiers as st

    assert st.decide_stage({}, "2025년 2학기는?", 2, context="시간표 알려줘")["kind"] == "timetable"
    assert st.decide_stage({}, "내 성적 알려줘", 1)["stage"] == "fast"
    assert st.decide_stage({}, "포털에서 성적 확인해줘", 1)["stage"] == "canonical"
    assert st.decide_stage({"kind": "grades", "offered": True, "turn": 1}, "응 확인해줘", 2)["accepted_offer"]
    assert not st.decide_stage({"kind": "grades", "offered": True, "turn": 1}, "학식 뭐야", 2).get("kind")
    assert st.fast_result_failed('{"data":401,"msg":"인증이 실패하였습니다."}')
    assert st.fast_result_failed('{"items": [], "total_count": 0}')
    assert not st.fast_result_failed(json.dumps(APP_TIMETABLE))

# --- 재귀 개선: 에피소드 기록·암묵 신호·경로 기억 주입 ---
def _collect_background(monkeypatch):
    jobs = []
    monkeypatch.setattr(runtime_module.AgentRuntime, "_spawn", lambda self, coro: jobs.append(coro))
    return jobs


def _run_jobs(jobs):
    import asyncio

    async def go():
        for j in jobs:
            await j
    asyncio.run(go())
    jobs.clear()


def _law_search(monkeypatch):
    from app.agent import knowledge_search as ks

    monkeypatch.setattr(ks.settings, "AI_SERVER_INTERNAL_API_KEY", "test-key")

    async def fake_search(args):
        return json.dumps({"count": 1, "results": [{"id": "K1", "source": "law", "cite": "인천대학교 학칙 제56조(취득학점수)",
                                                    "text": "3.5 이상인 자는 21학점까지"}]}, ensure_ascii=False)

    async def same(question, draft, evidence, today):
        return draft

    monkeypatch.setattr(runtime_module, "search_knowledge", fake_search)
    patch_review(monkeypatch, same)


def test_completed_turn_records_episode_and_candidate_route(monkeypatch):
    import asyncio
    from app.agent.episodes import episode_store
    from app.agent.route_memory import route_memory

    _law_search(monkeypatch)
    jobs = _collect_background(monkeypatch)
    use_llm(monkeypatch, [
        tool_step(("search_knowledge", {"queries": ["평점 3.7 수강신청 학점"]})),
        answer_step("평점 3.5 이상이면 21학점까지 신청할 수 있습니다."),
    ])
    events = start("평점 3.7이면 몇 학점까지 들을 수 있어?")
    _run_jobs(jobs)
    eps = asyncio.run(episode_store.episodes())
    assert len(eps) == 1 and eps[0].source == "prod"
    assert eps[0].refs == ["law:인천대학교 학칙 제56조"]
    assert eps[0].task_id == of_type(events, "TASK")[-1]["task_id"]
    routes = asyncio.run(route_memory.list_all())
    assert len(routes) == 1 and routes[0].status == "candidate" and eps[0].route_id == routes[0].route_id


def test_eval_requests_do_not_touch_route_memory(monkeypatch):
    import asyncio
    from app.agent.episodes import episode_store
    from app.agent.route_memory import route_memory

    _law_search(monkeypatch)
    jobs = _collect_background(monkeypatch)
    use_llm(monkeypatch, [
        tool_step(("search_knowledge", {"queries": ["평점 3.7 수강신청 학점"]})),
        answer_step("평점 3.5 이상이면 21학점까지 신청할 수 있습니다."),
    ])
    resp = client.post("/api/v1/agent/stream", headers={"X-Agent-Source": "eval"},
                       json={"message": "평점 3.7이면 몇 학점까지 들을 수 있어?", "client": "WEB", "clientContext": EXT_CTX})
    sse_events(resp)
    _run_jobs(jobs)
    assert [e.source for e in asyncio.run(episode_store.episodes())] == ["eval"]
    assert asyncio.run(route_memory.list_all()) == []


def test_correction_on_next_turn_is_a_negative_signal(monkeypatch):
    import asyncio
    from app.agent.episodes import episode_store
    from app.agent.route_memory import route_memory

    _law_search(monkeypatch)
    jobs = _collect_background(monkeypatch)
    use_llm(monkeypatch, [
        tool_step(("search_knowledge", {"queries": ["평점 3.7 수강신청 학점"]})),
        answer_step("평점 3.5 이상이면 21학점까지 신청할 수 있습니다."),
        answer_step("다시 확인해 보겠습니다."),
    ])
    events = start("평점 3.7이면 몇 학점까지 들을 수 있어?")
    _run_jobs(jobs)
    route = asyncio.run(route_memory.list_all())[0]
    asyncio.run(route_memory.apply_signal(route.route_id, "feedback_up"))
    task_id = of_type(events, "TASK")[-1]["task_id"]
    start("아니 그게 아니라 계절학기 학점 말이야", task_id=task_id)
    _run_jobs(jobs)
    sigs = asyncio.run(episode_store.signals())
    assert [(s.kind, s.turn) for s in sigs] == [("correction", 1)]
    assert asyncio.run(route_memory.get(route.route_id)).fail_count == 1


def test_confirmed_route_is_injected_only_with_flag(monkeypatch):
    import asyncio
    from app.agent.route_memory import route_memory

    q = "평점 3.7이면 몇 학점까지 들을 수 있어?"
    rec = asyncio.run(route_memory.observe(q, ["law:인천대학교 학칙 제56조"], ["search_knowledge"], "t0"))
    asyncio.run(route_memory.apply_signal(rec.route_id, "judge_pass"))
    jobs = _collect_background(monkeypatch)

    monkeypatch.setattr(runtime_module.settings, "ROUTE_MEMORY_V2", False)
    llm = use_llm(monkeypatch, [answer_step("답")])
    start(q)
    assert "확인된 답의 출처" not in llm.calls[0][0]["content"]

    monkeypatch.setattr(runtime_module.settings, "ROUTE_MEMORY_V2", True)
    llm = use_llm(monkeypatch, [answer_step("답")])
    start(q)
    system = llm.calls[0][0]["content"]
    assert "확인된 답의 출처" in system and "인천대학교 학칙 제56조" in system
    _run_jobs(jobs)


def test_portal_preference_skips_app_api(monkeypatch):
    use_source_tools(monkeypatch, APP_TIMETABLE)
    llm = use_recording_llm(monkeypatch, [tool_step((PORTAL, {})), answer_step("수강 과목입니다.")])
    ctx = dict(TOKEN_CTX, preferences={"sourcePreference": "portal"})
    start("이번 학기 시간표 알려줘", ctx=ctx)
    assert PORTAL in llm.tool_names[0] and "api_getTimeTables" not in llm.tool_names[0]


def test_expired_app_token_is_told_to_the_student(monkeypatch):
    use_source_tools(monkeypatch, {"error": "API request failed with status 401", "status_code": 401})
    llm = use_recording_llm(monkeypatch, [
        tool_step(("api_getTimeTables", {})),
        tool_step((PORTAL, {})),
        answer_step("인팁 로그인이 만료돼 학교 통합정보시스템 기록으로 확인했어요."),
    ])
    start("이번 학기 시간표 알려줘", ctx=TOKEN_CTX)
    tool_msg = [m for m in llm.calls[1] if m.get("role") == "tool"][-1]["content"]
    assert "인팁 로그인이 만료" in tool_msg


def test_token_found_under_any_context_name():
    from app.agent.runtime import RunContext, _has_user_token

    for key in ("auth", "authorization", "accessToken", "access_token", "token", "jwt"):
        rt = RunContext(client="WEB", client_context={key: "Bearer abc"}, exec_context={}, has_action_runner=False, is_app=False)
        assert _has_user_token(rt), key


# --- 인팁 설정 변경(알림·키워드·브리프·감시)은 승인 카드를 거친다 ---
class RecordingSettingsTool(FakeLookup):
    def __init__(self, name):
        super().__init__({"status": "ok"})
        self.name = name
        self.calls = []

    async def execute(self, arguments, context):
        self.calls.append(arguments)
        return self.result


def test_settings_change_waits_for_approval_then_runs(monkeypatch):
    tool = RecordingSettingsTool("action_notice_keyword")
    monkeypatch.setitem(tool_registry._tools, tool.name, tool)
    use_llm(monkeypatch, [
        tool_step(("action_notice_keyword", {"action": "ADD", "keyword": "장학금"})),
        answer_step("'장학금' 키워드 알림을 등록했어요."),
    ])
    events = start("장학금 공지 올라오면 알려줘", ctx={**EXT_CTX, "auth": "test-token"})
    confirm = of_type(events, "CONFIRM_REQUIRED")[0]["confirmation"]
    assert confirm["title"] == "공지 키워드 알림 변경"
    assert {"label": "키워드", "value": "장학금"} in confirm["details"]
    assert tool.calls == [], "승인 전에는 인팁 설정을 바꾸면 안 된다"

    task_id = of_type(events, "TASK")[0]["task_id"]
    events = resume(task_id, "confirmation", approved=True)
    assert tool.calls == [{"action": "ADD", "keyword": "장학금"}]
    assert task_status(events) == "completed"


def test_settings_listing_runs_without_approval(monkeypatch):
    tool = RecordingSettingsTool("action_notice_keyword")
    monkeypatch.setitem(tool_registry._tools, tool.name, tool)
    use_llm(monkeypatch, [
        tool_step(("action_notice_keyword", {"action": "LIST"})),
        answer_step("등록된 키워드는 장학금이에요."),
    ])
    events = start("내 공지 키워드 뭐 있어?")
    assert not of_type(events, "CONFIRM_REQUIRED")
    assert tool.calls == [{"action": "LIST"}]


def test_settings_change_policy():
    from app.agent.control_tools import is_mutation_tool

    def named(n):
        return RecordingSettingsTool(n)

    assert is_mutation_tool(named("action_manage_reminder"), {"action": "DELETE", "reminderId": 3})
    assert not is_mutation_tool(named("action_manage_reminder"), {"action": "LIST"})
    assert not is_mutation_tool(named("action_manage_reminder"), {})
    assert is_mutation_tool(named("action_daily_brief"), {"action": "UPDATE", "time": "08:30"})
    assert not is_mutation_tool(named("action_daily_brief"), {"action": "GET"})
    assert is_mutation_tool(named("api_action_daily_brief"), {"enabled": False})
    assert not is_mutation_tool(named("api_action_daily_brief"), {})
    assert is_mutation_tool(named("api_action_chat_push"), {"enabled": True})
    assert is_mutation_tool(named("api_action_notice_keyword"), {"keyword": "등록금"})
    assert is_mutation_tool(named("campus_seat_sniper_and_watch"), {"action": "WATCH"})
    assert not is_mutation_tool(named("api_action_campus_watch"), {"action": "LIST"})
    assert not is_mutation_tool(named("action_my_settings"), {})
