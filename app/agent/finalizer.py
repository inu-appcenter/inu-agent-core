"""
에이전트 턴 마무리: 학칙 근거 검토 스트리밍, 가드 적용 채팅 스트리밍, 도구 없는 최종 요약
"""
from typing import Any, AsyncGenerator, Callable, Dict, List, Optional

from app.agent.answer_review import EVIDENCE_CHARS, MIN_KEEP_RATIO
from app.agent.context_budget import compact_messages_to_budget, is_context_overflow_error
from app.agent.dates import today_kst
from app.agent.evidence_budget import build_review_evidence_pack
from app.agent.guards import (
    _EVIDENCE_ID_RE,
    _MenuPathGuard,
    _SPECIAL_TOKEN_RE,
    _TokenSanitizer,
    _check_menu_line,
    _norm_menu,
)
from app.agent.output_guard import PROMPT_LEAK_REFUSAL, contains_prompt_leak, sanitize_user_facing_text
from app.agent.state import AgentTask
from app.agent.turn_context import (
    _awaits_go_ahead,
    _did_work_this_turn,
    _review_question,
    _turn_auth_blocked,
    _turn_evidence,
    _turn_has_only_errors,
    _user_turn,
)
from app.core.config import settings
from app.core.logging import logger
from app.llm.schemas import AgentStreamEvent


def settle_turn_text_plan(task: AgentTask, content: str, streamed_content: bool) -> tuple[str, List[AgentStreamEvent]]:
    """도구 없이 나온 최종 응답의 유출/메뉴 가드를 적용하고, 계획 상태를 정착시킨다."""
    events: List[AgentStreamEvent] = []
    if content:
        if contains_prompt_leak(content, user_message=task.latest_user_message()):
            logger.warning(f"[AGENT_TASK] blocked prompt leak (post) in task={task.task_id}")
            content, streamed_content = PROMPT_LEAK_REFUSAL, False
        evidence = _norm_menu(_turn_evidence(task, include_prior_turns=2))
        content = "\n".join(_check_menu_line(l, evidence) for l in content.split("\n"))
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


async def stream_review_lines(
    task: AgentTask,
    draft: str,
    shown: List[str],
    *,
    review_tokens_fn: Callable[..., AsyncGenerator[str, None]],
    extra_evidence: str = "",
    rt: Optional[Any] = None,
) -> AsyncGenerator[str, None]:
    """검토 답을 줄 단위로 흘리고, 흘린 줄은 shown에 담는다."""
    evidence = build_review_evidence_pack(
        task,
        rt,
        extra_evidence=extra_evidence,
        total_chars=EVIDENCE_CHARS,
        include_prior_turns=2,
    )
    evidence_norm = _norm_menu(evidence)

    def clean(text: str) -> str:
        text = _EVIDENCE_ID_RE.sub("", _SPECIAL_TOKEN_RE.sub("", text))
        return "\n".join(_check_menu_line(l, evidence_norm) for l in text.split("\n"))

    threshold = len(draft.strip()) * MIN_KEEP_RATIO
    written, pending, started = 0, "", False
    try:
        async for token in review_tokens_fn(
            question=_review_question(task), draft=draft, evidence=evidence, today=today_kst().isoformat(),
        ):
            pending += token
            written += len(token)
            if not started:
                if written < threshold or not pending.strip():
                    continue
                started = True
                pending = pending.lstrip()
            if "\n" in pending:
                done, pending = pending.rsplit("\n", 1)
                line = clean(done) + "\n"
                shown.append(line)
                yield line
    except Exception as e:
        logger.warning(f"[AGENT] regulation answer review failed in task={task.task_id}: {e}")
        if not started:
            return
    if not started:
        logger.warning(f"[AGENT] regulation answer review looked truncated ({written} < {threshold:.0f}); keeping draft")
        return
    if pending.strip():
        line = clean(pending)
        shown.append(line)
        yield line


async def stream_guarded_chat(
    messages: List[Dict[str, Any]],
    evidence: str,
    *,
    stream_chat_fn: Callable[..., AsyncGenerator[str, None]],
) -> AsyncGenerator[tuple[AgentStreamEvent, str], None]:
    """특수 토큰 및 미확인 메뉴 경로 가드를 적용해 LLM 스트리밍 토큰을 방출한다."""
    sanitizer = _TokenSanitizer()
    menu_guard = _MenuPathGuard(evidence)
    async for token in stream_chat_fn(messages=messages):
        visible = menu_guard.feed(sanitizer.feed(token))
        if visible:
            yield AgentStreamEvent(event_type="TOKEN", content=visible), visible
    tail = menu_guard.feed(sanitizer.flush()) + menu_guard.flush()
    if tail:
        yield AgentStreamEvent(event_type="TOKEN", content=tail), tail


async def finalize_without_tools_stream(
    task: AgentTask,
    system_prompt: str,
    prompt_messages: List[Dict[str, Any]],
    note: str,
    *,
    stream_chat_fn: Callable[..., AsyncGenerator[str, None]],
    extra_evidence: str = "",
) -> AsyncGenerator[AgentStreamEvent, None]:
    """도구 호출 예산 소진 또는 루프 종료 시 최종 답변만 생성해 스트리밍한다."""
    messages = [{"role": "system", "content": system_prompt}] + prompt_messages
    messages.append({"role": "system", "content": note + " 도구는 더 호출할 수 없으니 call: 형식을 쓰지 말고 답변 글만 쓰세요."})
    messages = compact_messages_to_budget(messages, max_context_tokens=settings.LLM_CONTEXT_WINDOW)
    evidence = "\n".join(p for p in (extra_evidence, _turn_evidence(task, include_prior_turns=2)) if p)
    chunks: List[str] = []
    try:
        async for ev, visible in stream_guarded_chat(messages, evidence, stream_chat_fn=stream_chat_fn):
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
        async for ev, visible in stream_guarded_chat(compact_msgs, evidence, stream_chat_fn=stream_chat_fn):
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
