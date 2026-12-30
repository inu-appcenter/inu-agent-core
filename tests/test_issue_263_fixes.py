"""Tests for issue #263 (sugang info guidance vs site refusal, backticked menu code stripping, advisor fast-path boosting, anti-duplicate streaming note)."""
from unittest.mock import AsyncMock, MagicMock, patch

import pytest

from app.agent.loop_step import _build_ambient_site_hint
from app.agent.output_guard import _TokenSanitizer, sanitize_user_facing_text
from app.agent.prompts import build_agent_system_prompt
from app.agent.skills import match_skill_excerpts
from app.agent.state import AgentTask
from app.agent.tool_selector import select_tools_for_turn
from app.agent.turn_context import RunContext


def _stream_sanitize(raw: str, chunk_size: int) -> str:
    san = _TokenSanitizer()
    parts = []
    for i in range(0, len(raw), chunk_size):
        out = san.feed(raw[i : i + chunk_size])
        if out:
            parts.append(out)
    tail = san.flush()
    if tail:
        parts.append(tail)
    return "".join(parts)


@pytest.mark.parametrize("chunk_size", [1, 2, 3, 5, 7, 13, 50])
@pytest.mark.parametrize(
    "snippet",
    [
        "(메뉴 ID: `M003245`)",
        "(메뉴 코드: `M003360`)",
        "(메뉴 번호: `M001234`)",
        "`M003899`",
    ],
)
def test_token_sanitizer_strips_backticked_menu_codes_cleanly(chunk_size: int, snippet: str):
    raw = f"경로: [졸업유예신청] 메뉴 {snippet} 이용. https://erp.inu.ac.kr:8443/nx/#menu=M003245 BM003351"
    out = _stream_sanitize(raw, chunk_size)
    assert "메뉴 ID" not in out
    assert "메뉴 코드" not in out
    assert "메뉴 번호" not in out
    assert "``" not in out
    assert "M003899" not in out
    assert "M003360" not in out
    assert "M001234" not in out
    assert "https://erp.inu.ac.kr:8443/nx/#menu=M003245" in out
    assert "BM003351" in out


def test_sanitize_user_facing_text_strips_backticked_menu_label():
    out = sanitize_user_facing_text("포털 [졸업유예신청] (메뉴 ID: `M003245`) https://erp.inu.ac.kr:8443/nx/#menu=M003245")
    assert "메뉴 ID" not in out
    assert "``" not in out
    assert "https://erp.inu.ac.kr:8443/nx/#menu=M003245" in out


def test_match_skill_excerpts_boost_and_ambient_hint_for_advisor():
    excerpts = match_skill_excerpts("내 담임교수님 누구고 연구실 어디야", boost_site_ids={"portal"})
    joined = "\n".join("\n".join(e["lines"]) for e in excerpts)
    assert "action_portal_get_academic_record" in joined

    task = AgentTask(
        task_id="t_adv",
        user_id="u1",
        messages=[{"role": "user", "content": "내 담임교수님 누구고 연구실 어디야"}],
    )
    hint = _build_ambient_site_hint(task)
    assert "[portal 가이드 발췌]" in hint
    assert "action_portal_get_academic_record" in hint

    assert match_skill_excerpts("오늘 점심 학식 뭐야") == []
    assert match_skill_excerpts("안녕") == []


@pytest.mark.asyncio
async def test_select_tools_includes_top_matched_site_fast_tools():
    task = AgentTask(
        task_id="t_sel",
        user_id="u1",
        messages=[{"role": "user", "content": "내 담임교수님 누구고 연구실 어디야"}],
    )
    rt = RunContext(client="WEB", client_context={}, exec_context={}, has_action_runner=True, is_app=False)
    fake_retriever = MagicMock()
    fake_retriever.is_indexed = True
    fake_retriever.retrieve = AsyncMock(return_value=[])
    tools = await select_tools_for_turn(task, rt, retriever=fake_retriever)
    names = [t.name for t in tools]
    assert "action_portal_get_academic_record" in names


def test_system_prompt_separates_course_reg_info_from_site_refusal():
    prompt = build_agent_system_prompt(client="web", has_action_runner=True, browser_mode="client")
    assert "수강신청 정보 안내" in prompt
    assert "수강신청 어떻게 해?" in prompt
    assert "직접 접속·대행·대기열 우회·새로고침 스크립트" in prompt
    assert "긴 서두를 먼저 쓰지 말고" in prompt


@pytest.mark.asyncio
async def test_runtime_sets_no_repeat_note_when_streaming_before_tool_call():
    from app.agent.runtime import AgentRuntime

    runtime = AgentRuntime()
    task = AgentTask(
        task_id="t_dup",
        user_id="u1",
        messages=[{"role": "user", "content": "인천대 서울캠퍼스 셔틀 알려줘"}],
    )
    rt = RunContext(client="WEB", client_context={}, exec_context={}, has_action_runner=True, is_app=False)

    captured_notes = []
    call_idx = 0

    async def fake_stream_step(messages, tool_schemas, hold, **kwargs):
        nonlocal call_idx
        captured_notes.append(messages[0]["content"])
        call_idx += 1
        if call_idx == 1:
            yield (
                None,
                {
                    "content": "서울캠퍼스는 없습니다.",
                    "tool_calls": [
                        {"id": "c1", "type": "function", "function": {"name": "search_notices", "arguments": {"query": "셔틀"}}}
                    ],
                },
                True,
                [],
            )
        else:
            yield (None, {"content": "송도캠퍼스 셔틀 안내입니다.", "tool_calls": []}, False, [])

    async def fake_run_tool_batch(*args, **kwargs):
        if False:
            yield

    with (
        patch("app.agent.runtime.load_memory_hints", AsyncMock(return_value="")),
        patch("app.agent.runtime.stream_model_step", fake_stream_step),
        patch("app.agent.runtime.run_tool_batch", fake_run_tool_batch),
        patch.object(runtime, "_select_tools", AsyncMock(return_value=[])),
        patch.object(runtime, "_finish_turn_text", lambda *a, **kw: _empty_agen()),
    ):
        async for _ in runtime._run_loop(task, rt):
            pass

    assert len(captured_notes) >= 2
    assert "이미 출력한 서두를 반복하지 말고" in captured_notes[1]


async def _empty_agen():
    if False:
        yield
