"""
에이전트 루프 스텝 준비, LLM 스트리밍 호출 및 무도구 응답 가드 평가
"""
from dataclasses import dataclass, field
import json
import re
from typing import Any, AsyncGenerator, Callable, Dict, List, Optional

from app.agent.browser.controller import browser_tool_schemas
from app.agent.context_budget import compact_messages_to_budget, is_context_overflow_error
from app.agent.control_tools import control_tool_schemas
from app.agent.guards import (
    _ABSENCE_NOTE,
    _ABSENCE_RE,
    _LEAKED_CALL_START_RE,
    _MenuPathGuard,
    _SPECIAL_TOKEN_RE,
    _TokenSanitizer,
    _UNCHECKED_NO_RE,
    _broad_question_note,
)
from app.agent.campus_search import campus_search_enabled, search_campus_web_schema
from app.agent.knowledge_search import SEARCH_KNOWLEDGE, knowledge_search_enabled, search_knowledge_schema
from app.agent.notice_search import SEARCH_NOTICES, search_notices_schema
from app.agent.output_guard import PROMPT_LEAK_REFUSAL, contains_prompt_leak
from app.agent.playbook import playbook_store
from app.agent.policy import (
    find_date_weekday_mismatch,
    is_context_dependent_followup,
    is_false_completion_after_decline,
    is_lms_query,
    is_reformat_followup,
    is_zero_tool_allowed_turn,
    needs_factual_tool_check,
)
from app.agent.skills import get_guide_body, match_relevant_guide_id
from app.agent.state import AgentTask
from app.agent.tool_selector import _followup_search_args, source_prompt_note
from app.agent.turn_context import CallOutcome, RunContext, _turn_auth_blocked, _turn_has_only_errors, _user_turn, task_source
from app.core.config import settings
from app.core.logging import logger
from app.llm.schemas import AgentStreamEvent
from app.tools.base import BaseTool


@dataclass
class LoopState:
    steps: int = 0
    retry_note: str = ""
    retried_broken_call: bool = False
    retried_unchecked_no: bool = False
    retried_zero_tool_fact: bool = False
    retried_date_mismatch: bool = False
    retried_decline_guard: bool = False
    checked_absence: bool = False
    repeat_counts: Dict[str, int] = field(default_factory=dict)
    consecutive_browser_steps: int = 0
    playbook_hint_text: str = ""


async def prepare_step_inputs(
    task: AgentTask,
    rt: RunContext,
    ls: LoopState,
    *,
    domain_tools: List[BaseTool],
    system_prompt: str,
    prompt_messages: List[Dict[str, Any]],
    weekday_premise_fn: Callable[[AgentTask], str],
    with_today_weekday_fn: Callable[[Dict[str, Any]], Dict[str, Any]],
) -> tuple[List[Dict[str, Any]], List[Dict[str, Any]], bool]:
    """이번 스텝에 모델로 보낼 시스템 프롬프트·대화 이력·도구 스키마를 조립한다."""
    tool_schemas = (
        control_tool_schemas()
        + [search_notices_schema()]
        + ([search_knowledge_schema()] if knowledge_search_enabled() else [])
        + ([search_campus_web_schema()] if campus_search_enabled() else [])
        + browser_tool_schemas()
        + [with_today_weekday_fn(t.get_schema()) for t in domain_tools]
    )
    rt.offered_tools = {t["function"]["name"] for t in tool_schemas if t.get("function")}

    notes = [
        weekday_premise_fn(task),
        _broad_question_note(task),
        ls.playbook_hint_text,
        source_prompt_note(task),
    ]
    if rt.prefetched_knowledge:
        prefetch_block = (
            "[사전 조회된 학교 공식 근거 — 최우선 참고]\n"
            "아래는 질문에 대해 학교 공식 자료(학칙·공지·안내 페이지)에서 미리 조회한 근거입니다.\n"
            "- 이 근거로 충분히 답할 수 있으면 근거의 정확한 명칭·수치·주의사항·출처 URL을 그대로 써서 답하세요.\n"
            "- 근거에 없는 앱 이름·절차·메뉴 경로·권장사항을 지어내지 마세요.\n"
            "- 개인 학적/성적/시간표 조회나 추가 공지·페이지 확인이 필요하면 필요한 도구를 이어서 호출하세요.\n"
            "- 사전 조회 근거에 답이 없으면 바로 확인 불가로 단정하지 말고 search_campus_web, search_notices, browser_open 등 필요한 도구를 이어서 호출하세요.\n"
            f"{rt.prefetched_knowledge}"
        )
        if settings.REVIEW_SHORT_DRAFT:
            prefetch_block += (
                "\n[초안 작성]: 이 답은 서버가 근거와 대조해 다시 씁니다. 결론과 근거에서 찾은 사실"
                "(명칭·숫자·조건·예외·주의사항·출처 URL)만 짧은 항목으로 쓰세요. 인사·꾸밈말은 쓰지 마세요."
            )
        notes.append(prefetch_block)
    if rt.prefetched_campus_web:
        notes.append(
            "[사전 조회된 교내 사이트 통합검색 근거]\n"
            "아래는 본교 안내(캠퍼스맵 건물·호실·시설 포함)·학과·패밀리 사이트 통합검색에서 미리 찾은 근거입니다.\n"
            "- 질문의 답이 여기에 있으면 정확한 명칭·위치·호실·수치·출처 URL을 그대로 써서 답하세요.\n"
            "- 세부 원문이나 첨부가 더 필요하면 해당 URL을 browser_open으로 확인하세요.\n"
            f"{rt.prefetched_campus_web}"
        )
    if task.browser.get("refresh_pending"):
        notes.append(
            "[작업 화면] 사용자가 브라우저를 직접 조작한 뒤 돌려줬습니다. 화면이 바뀌었을 수 있으니 "
            "먼저 browser_read로 지금 화면을 확인하고, 사용자가 해 둔 입력을 지우지 말고 이어서 진행하세요."
        )
    matched_guide_id = match_relevant_guide_id(task.latest_user_message())
    if matched_guide_id:
        guide_body = get_guide_body(matched_guide_id)
        if guide_body:
            notes.append(f"[자동 참고 사이트 가이드: {matched_guide_id}]\n{guide_body}")
    declined_pending = (
        task.declined_turn == _user_turn(task)
        and task.approved_mutations_turn != _user_turn(task)
    )
    if declined_pending:
        notes.append(
            "[실행 상태] 사용자가 이번 요청의 승인 카드를 취소(거절)했습니다. "
            "작업이 등록·예약·실행되었다고 절대 말하지 말고, 취소되었음을 알린 뒤 바꿀 조건이 있는지 물어보세요."
        )
    if ls.retry_note:
        notes.append(f"[이번 단계 안내] {ls.retry_note}")
        ls.retry_note = ""

    full_sys = "\n\n".join([system_prompt] + [n for n in notes if n])
    messages = [{"role": "system", "content": full_sys}] + prompt_messages
    compacted = compact_messages_to_budget(messages, tool_schemas, max_context_tokens=settings.LLM_CONTEXT_WINDOW)
    return compacted, tool_schemas, declined_pending


async def stream_model_step(
    messages: List[Dict[str, Any]],
    tool_schemas: List[Dict[str, Any]],
    evidence: str,
    hold: bool,
    review: bool,
    *,
    stream_chat_with_tools_fn: Callable[..., Any],
    chat_with_tools_fn: Callable[..., Any],
) -> AsyncGenerator[tuple[Optional[AgentStreamEvent], Optional[Dict[str, Any]], bool, List[str]], None]:
    """한 스텝의 모델 스트리밍 호출과 컨텍스트 초과 시 비스트리밍 폴백을 수행한다."""
    response = None
    streamed_content = False
    sanitizer = _TokenSanitizer()
    menu_guard = _MenuPathGuard(evidence)
    held: List[str] = []
    try:
        async for event_type, data in stream_chat_with_tools_fn(
            messages=messages, tools=tool_schemas, tool_choice="auto", temperature=0.1,
        ):
            if event_type == "thinking_chunk" and data:
                yield AgentStreamEvent(event_type="THINKING", thinking=data), None, streamed_content, held
            elif event_type == "content_chunk" and data:
                streamed_content = True
                visible = menu_guard.feed(sanitizer.feed(data))
                if visible and (hold or review):
                    held.append(visible)
                elif visible:
                    yield AgentStreamEvent(event_type="TOKEN", content=visible), None, streamed_content, held
            elif event_type == "done":
                response = data
        tail = menu_guard.feed(sanitizer.flush()) + menu_guard.flush()
        if tail and (hold or review):
            held.append(tail)
        elif tail:
            yield AgentStreamEvent(event_type="TOKEN", content=tail), None, streamed_content, held
    except Exception as e:
        logger.warning(f"[AGENT_TASK] streaming step failed: {e}; trying non-streaming")
        retry_msgs = messages
        if is_context_overflow_error(e):
            retry_msgs = compact_messages_to_budget(
                messages, tool_schemas, max_context_tokens=max(8192, int(settings.LLM_CONTEXT_WINDOW * 0.65))
            )
            streamed_content = False
            held = []
        try:
            response = await chat_with_tools_fn(
                messages=retry_msgs, tools=tool_schemas, tool_choice="auto", temperature=0.1,
            )
        except Exception as fb:
            raise RuntimeError(f"LLM 호출에 실패했습니다: {fb}") from fb
    yield None, (response or {}), streamed_content, held


def evaluate_no_tool_guards(
    task: AgentTask,
    ls: LoopState,
    content: str,
    held: List[str],
    streamed_content: bool,
    *,
    followup_hold: bool,
    absence_hold: bool,
    declined_pending: bool,
    zero_tool_hold: bool,
    date_hold: bool,
    assign_call_ids_fn: Callable[[Dict[str, Any]], List[Dict[str, Any]]],
    has_prior_evidence: bool = False,
) -> tuple[bool, str, List[Dict[str, Any]], List[str], bool]:
    """도구 호출 없이 끝난 응답을 검증해 재시도 여부 또는 강제 도구 호출을 반환한다."""
    if (_SPECIAL_TOKEN_RE.search(content) or _LEAKED_CALL_START_RE.search(content)) and not ls.retried_broken_call:
        logger.warning(f"[AGENT_TASK] broken tool call text in task={task.task_id}; retrying once")
        ls.retried_broken_call = True
        ls.retry_note = (
            "직전 응답에서 도구 호출 형식이 깨졌습니다. 할 일을 말로 예고하지 말고, "
            "필요한 도구를 올바른 형식으로 바로 호출하세요. 도구가 필요 없으면 최종 답변만 쓰세요."
        )
        return True, content, [], held, streamed_content

    cleaned = _SPECIAL_TOKEN_RE.sub("", content).strip() if _SPECIAL_TOKEN_RE.search(content) else content
    if absence_hold and _ABSENCE_RE.search(cleaned) and not re.search(r"로그인|연동", cleaned):
        logger.warning(f"[AGENT_TASK] absence claim without opening a page in task={task.task_id}; asking to check")
        ls.checked_absence = True
        ls.retry_note = _ABSENCE_NOTE
        return True, cleaned, [], held, streamed_content

    if followup_hold and _UNCHECKED_NO_RE.search(cleaned):
        args = _followup_search_args(task)
        logger.warning(f"[AGENT_TASK] 'not found' answer without tool call in task={task.task_id}; searching: {args}")
        ls.retried_unchecked_no = True
        forced = assign_call_ids_fn({"tool_calls": [{"type": "function", "function": {"name": SEARCH_NOTICES, "arguments": args}}]})
        return False, "", forced, [], streamed_content

    failed_or_blocked = _turn_auth_blocked(task) or _turn_has_only_errors(task)
    if (declined_pending or failed_or_blocked) and is_false_completion_after_decline(cleaned):
        if not ls.retried_decline_guard:
            reason = "승인 요청이 취소" if declined_pending else "도구 실행이 실패했거나 인증이 필요해 완료되지 않"
            logger.warning(f"[AGENT_TASK] blocked false completion ({reason}) in task={task.task_id}; retrying")
            ls.retried_decline_guard = True
            ls.retry_note = f"방금 작업은 {reason}았습니다. 절대 저장·등록·수정·기억되었다고 말하지 말고 실패 또는 필요한 조치만 사실대로 안내하세요."
            return True, cleaned, [], held, streamed_content
        fallback = (
            "요청하신 작업은 취소되어 실행되지 않았습니다. 조건을 바꿔서 다시 진행할까요?"
            if declined_pending
            else "요청하신 작업을 처리하지 못해 변경이나 저장이 이뤄지지 않았어요. 로그인 상태나 입력 조건을 확인한 뒤 다시 시도해 주세요."
        )
        return False, fallback, [], [], False

    if contains_prompt_leak(cleaned, user_message=task.latest_user_message()):
        logger.warning(f"[AGENT_TASK] blocked prompt leak in task={task.task_id}")
        return False, PROMPT_LEAK_REFUSAL, [], [], False

    if zero_tool_hold:
        user_q = task.latest_user_message()
        prior_followup_allowed = has_prior_evidence and (
            is_reformat_followup(user_q) or is_context_dependent_followup(user_q)
        )
        should_block = (
            (settings.DEFAULT_DENY_UNGROUNDED_ENABLED and not is_zero_tool_allowed_turn(user_q, cleaned, has_prior_evidence))
            or (needs_factual_tool_check(cleaned) and not prior_followup_allowed)
        )
        if should_block:
            if is_lms_query(user_q):
                inj_name = "read_site_guide"
                inj_args: Dict[str, Any] = {"site_id": "lms"}
            elif knowledge_search_enabled():
                inj_name = SEARCH_KNOWLEDGE
                inj_args = {"queries": [user_q]}
            else:
                inj_name = SEARCH_NOTICES
                inj_args = _followup_search_args(task)
            logger.warning(f"[AGENT_TASK] blocked zero-tool ungrounded claim in task={task.task_id}; forcing {inj_name}")
            ls.retried_zero_tool_fact = True
            forced = assign_call_ids_fn({"tool_calls": [{"type": "function", "function": {"name": inj_name, "arguments": inj_args}}]})
            return False, "", forced, [], False

    if date_hold:
        mismatch = find_date_weekday_mismatch(cleaned)
        if mismatch:
            logger.warning(f"[AGENT_TASK] date-weekday mismatch in task={task.task_id}; retrying")
            ls.retried_date_mismatch = True
            ls.retry_note = mismatch
            return True, cleaned, [], held, streamed_content

    return False, cleaned, [], held, streamed_content


def has_tool_call_date_mismatch(
    task: AgentTask, ls: LoopState, tool_calls: List[Dict[str, Any]]
) -> bool:
    for tc in tool_calls:
        fn_name = tc.get("function", {}).get("name")
        if fn_name in ("ask_user", "request_confirmation"):
            mismatch = find_date_weekday_mismatch(json.dumps(tc.get("function", {}).get("arguments") or {}, ensure_ascii=False))
            if mismatch:
                logger.warning(f"[AGENT_TASK] date-weekday mismatch in {fn_name} for task={task.task_id}; retrying")
                ls.retried_date_mismatch = True
                ls.retry_note = mismatch
                return True
    return False


async def run_tool_batch(
    task: AgentTask,
    rt: RunContext,
    ls: LoopState,
    tool_calls: List[Dict[str, Any]],
    *,
    handle_call_fn: Callable[..., AsyncGenerator[AgentStreamEvent, None]],
    pause_fn: Callable[..., AsyncGenerator[AgentStreamEvent, None]],
    finalize_fn: Callable[..., AsyncGenerator[AgentStreamEvent, None]],
) -> AsyncGenerator[tuple[Optional[AgentStreamEvent], bool], None]:
    """이번 스텝의 도구 호출 배치를 실행하고 루프 가드·일시정지를 처리한다."""
    for idx, tc in enumerate(tool_calls):
        tc_name = tc["function"]["name"]
        tc_args = tc["function"].get("arguments") or {}
        call_sig = f"{tc_name}:{json.dumps(tc_args, sort_keys=True, ensure_ascii=False)}"
        ls.repeat_counts[call_sig] = ls.repeat_counts.get(call_sig, 0) + 1
        ls.consecutive_browser_steps = ls.consecutive_browser_steps + 1 if tc_name in ("browser_type", "browser_click") else 0

        if ls.repeat_counts[call_sig] >= 3 or ls.consecutive_browser_steps >= 10:
            logger.warning(
                f"[AGENT_TASK] loop guard triggered task={task.task_id} sig={call_sig[:120]} "
                f"repeats={ls.repeat_counts[call_sig]} browser_steps={ls.consecutive_browser_steps}"
            )
            task.turn_meta["loop_guard"] = True
            if task.injected_playbooks and task_source(task) == "prod" and not settings.ROUTE_MEMORY_V2:
                try:
                    await playbook_store.record_failure(task.injected_playbooks)
                except Exception as e:
                    logger.warning(f"[AGENT_TASK] playbook failure record failed: {e}")
            async for ev in finalize_fn(
                task,
                rt,
                note=(
                    "같은 도구나 화면 탐색이 반복되어 추가 시도를 멈췄습니다. "
                    "지금까지 확인된 사실과 사용자가 직접 확인할 수 있는 공식 경로만 간결히 정리해 답하세요. "
                    "확인하지 못한 내용은 추측하지 말고 솔직히 밝히세요."
                ),
            ):
                yield ev, False
            yield None, True
            return

        prev_url = task.browser.get("url")
        outcome = CallOutcome()
        async for ev in handle_call_fn(task, rt, tc, outcome):
            yield ev, False
        if task.browser.get("url") != prev_url:
            ls.consecutive_browser_steps = 0
        if outcome.pending is not None:
            outcome.pending.payload["skipped_call_ids"] = [
                {"id": later["id"], "name": later["function"]["name"]} for later in tool_calls[idx + 1:]
            ]
            async for ev in pause_fn(task, outcome):
                yield ev, False
            yield None, True
            return
        task.messages.append({
            "role": "tool",
            "tool_call_id": tc["id"],
            "name": tc["function"]["name"],
            "content": outcome.content or "{}",
        })
    yield None, False
