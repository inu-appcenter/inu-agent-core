"""
에이전트 턴 마무리: 가드 적용 스트리밍, 계획 상태 정착, 도구 없는 최종 요약
"""
from typing import Any, AsyncGenerator, Callable, Dict, List

from app.agent.context_budget import compact_messages_to_budget, is_context_overflow_error
from app.agent.output_guard import (
    PROMPT_LEAK_REFUSAL,
    _TokenSanitizer,
    contains_prompt_leak,
    sanitize_user_facing_text,
)
from app.agent.state import AgentTask
from app.agent.turn_context import (
    _awaits_go_ahead,
    _did_work_this_turn,
    _turn_auth_blocked,
    _turn_has_only_errors,
    _user_turn,
)
from app.core.config import settings
from app.core.logging import logger
from app.llm.schemas import AgentStreamEvent


def settle_turn_text_plan(task: AgentTask, content: str, streamed_content: bool) -> tuple[str, List[AgentStreamEvent]]:
    """최종 응답의 제어 토큰·유출 정제 후, 실제 성공 실행 여부에 따라 계획 상태를 정착시킨다."""
    events: List[AgentStreamEvent] = []
    if content:
        if contains_prompt_leak(content, user_message=task.latest_user_message()):
            logger.warning(f"[AGENT_TASK] blocked prompt leak (post) in task={task.task_id}")
            content, streamed_content = PROMPT_LEAK_REFUSAL, False
        content = sanitize_user_facing_text(content)

    if content.strip():
        if not streamed_content:
            events.append(AgentStreamEvent(event_type="TOKEN", content=content))
        task.messages.append({"role": "assistant", "content": content})
        if task.plan and any(p.status != "completed" for p in task.plan):
            incomplete = (
                task.declined_turn == _user_turn(task)
                or _awaits_go_ahead(content)
                or not _did_work_this_turn(task)
                or _turn_auth_blocked(task)
                or _turn_has_only_errors(task)
            )
            for p in task.plan:
                if not incomplete:
                    p.status = "completed"
                elif p.status == "in_progress":
                    p.status = "pending"
            events.append(AgentStreamEvent(event_type="PLAN", task_id=task.task_id, plan=task.plan))
    return content, events


async def stream_guarded_chat(
    messages: List[Dict[str, Any]],
    *,
    stream_chat_fn: Callable[..., AsyncGenerator[str, None]],
) -> AsyncGenerator[tuple[AgentStreamEvent, str], None]:
    """특수 제어 토큰 및 누출된 call: 접두부만 정제해 LLM 스트리밍 토큰을 방출한다."""
    sanitizer = _TokenSanitizer()
    async for token in stream_chat_fn(messages=messages):
        visible = sanitizer.feed(token)
        if visible:
            yield AgentStreamEvent(event_type="TOKEN", content=visible), visible
    tail = sanitizer.flush()
    if tail:
        yield AgentStreamEvent(event_type="TOKEN", content=tail), tail


async def finalize_without_tools_stream(
    task: AgentTask,
    system_prompt: str,
    prompt_messages: List[Dict[str, Any]],
    note: str,
    *,
    stream_chat_fn: Callable[..., AsyncGenerator[str, None]],
) -> AsyncGenerator[AgentStreamEvent, None]:
    """도구 호출 예산 소진 또는 루프 종료 시 최종 답변만 생성해 스트리밍한다."""
    messages = [{"role": "system", "content": system_prompt}] + prompt_messages
    messages.append({"role": "system", "content": note + " 도구는 더 호출할 수 없으니 답변 글만 쓰세요."})
    messages = compact_messages_to_budget(messages, max_context_tokens=settings.LLM_CONTEXT_WINDOW)
    chunks: List[str] = []
    try:
        async for ev, visible in stream_guarded_chat(messages, stream_chat_fn=stream_chat_fn):
            chunks.append(visible)
            yield ev
    except Exception as e:
        if not is_context_overflow_error(e):
            raise
        logger.warning(f"[AGENT_TASK] finalize overflow in task={task.task_id}; compacting aggressively")
        chunks = []
        compact_msgs = compact_messages_to_budget(
            messages, max_context_tokens=max(8192, int(settings.LLM_CONTEXT_WINDOW * 0.6))
        )
        async for ev, visible in stream_guarded_chat(compact_msgs, stream_chat_fn=stream_chat_fn):
            chunks.append(visible)
            yield ev

    text = sanitize_user_facing_text("".join(chunks))
    if contains_prompt_leak(text, user_message=task.latest_user_message()):
        text = PROMPT_LEAK_REFUSAL
        yield AgentStreamEvent(event_type="TOKEN", content=text)
    if not text:
        text = "확인한 정보로 답변을 만들지 못했어요. 질문을 조금 바꿔서 다시 말씀해 주세요."
        yield AgentStreamEvent(event_type="TOKEN", content=text)
    task.messages.append({"role": "assistant", "content": text})
    if task.plan and any(p.status == "in_progress" for p in task.plan):
        for p in task.plan:
            if p.status == "in_progress":
                p.status = "pending"
        yield AgentStreamEvent(event_type="PLAN", task_id=task.task_id, plan=task.plan)
