"""
에이전트 루프 스텝 준비, LLM 스트리밍 호출 및 최소 안전 검증
"""
from dataclasses import dataclass, field
import json
import re
from typing import Any, AsyncGenerator, Callable, Dict, List, Optional

from app.agent.browser.controller import BROWSER_TOOL_NAMES, browser_tool_schemas
from app.agent.campus_search import SEARCH_CAMPUS_WEB, campus_search_enabled, search_campus_web_schema
from app.agent.context_budget import compact_messages_to_budget, is_context_overflow_error
from app.agent.control_tools import (
    CONTROL_TOOL_NAMES,
    control_tool_schemas,
    is_mutation_tool,
    self_settings_change_info,
)
from app.agent.knowledge_search import SEARCH_KNOWLEDGE, knowledge_search_enabled, search_knowledge_schema
from app.agent.notice_search import SEARCH_NOTICES, search_notices_schema
from app.agent.output_guard import (
    PROMPT_LEAK_REFUSAL,
    _LEAKED_CALL_START_RE,
    _SPECIAL_TOKEN_RE,
    _TokenSanitizer,
    contains_prompt_leak,
)
from app.agent.policy import has_required_auth, is_false_completion_after_decline, tool_auth_kind
from app.agent.state import AgentTask
from app.agent.route_memory import resolve_goal_question
from app.agent.skills import match_skill_excerpts
from app.agent.tool_selector import _hidden_legacy_tools, previous_user_message
from app.agent.turn_context import (
    CallOutcome,
    RunContext,
    _turn_auth_blocked,
    _turn_has_failed_mutation,
    _turn_has_only_errors,
    _user_turn,
)
from app.core.config import settings
from app.core.logging import logger
from app.llm.schemas import AgentStreamEvent
from app.tools.action_tool import ClientActionTool
from app.tools.agent_job_tool import SCHEDULE_AGENT_JOB
from app.tools.base import BaseTool
from app.tools.registry import tool_registry

_BUILTIN_READONLY_TOOLS = frozenset({SEARCH_NOTICES, SEARCH_KNOWLEDGE, SEARCH_CAMPUS_WEB})
_DISALLOWED_PARALLEL_TOOLS = frozenset({"campus_client_browse", SCHEDULE_AGENT_JOB})


def _is_safe_parallel_server_readonly(tc: Dict[str, Any], rt: RunContext) -> bool:
    """client_action 대기 중에도 인터럽트·상태 변경 없이 선실행 가능한 서버 읽기 전용 도구인지 판별한다."""
    fn = tc.get("function") or {}
    tc_name = str(fn.get("name") or "")
    raw_args = fn.get("arguments")
    if raw_args is not None and not isinstance(raw_args, dict):
        return False
    tc_args = raw_args if isinstance(raw_args, dict) else {}
    if tc_name in _BUILTIN_READONLY_TOOLS:
        return True
    if (
        tc_name in CONTROL_TOOL_NAMES
        or tc_name in BROWSER_TOOL_NAMES
        or tc_name in _DISALLOWED_PARALLEL_TOOLS
        or tc_name in _hidden_legacy_tools()
    ):
        return False
    tool = tool_registry.get_tool(tc_name)
    if tool is None:
        return False
    if tool.name != tc_name and tool.name not in rt.offered_tools:
        return False
    if isinstance(tool, ClientActionTool):
        return False
    if tool_auth_kind(tool.name, tool) == "agent" and not has_required_auth(tool.name, tool, rt.exec_context):
        return False
    if self_settings_change_info(tool, tc_args) is not None:
        return False
    # auto_safe 설정이더라도 일시정지 중인 client_action 뒤에서 저위험 DB 변경이 일어나지 않도록 confirm_all 기준으로 검사
    if is_mutation_tool(tool, tc_args, autonomy_level="confirm_all"):
        return False
    return True


@dataclass
class LoopState:
    steps: int = 0
    retry_note: str = ""
    retried_broken_call: bool = False
    retried_decline_guard: bool = False
    retried_action_promise: bool = False
    repeat_counts: Dict[str, int] = field(default_factory=dict)
    consecutive_browser_steps: int = 0
    route_hint_text: str = ""


_USER_PROMPT_REQUEST_RE = re.compile(
    r"(\?|할까요|드릴까요|알려\s*주세|알려\s*주시면|입력해\s*주세|말씀해\s*주세|선택해\s*주세|확인해\s*주세|준비해\s*주세|연동해\s*주세|원하시면|필요하시면|괜찮으시면|말씀하시면)"
)
_UNFULFILLED_PROMISE_RE = re.compile(
    r"(잠시만\s*기다려\s*주세(?:요|용)"
    r"|(?:다시|바로|이어서|계속|바꿔서|변경해서|이동해서|선택해서|열어서)\s*(?:다시\s*)?"
    r"(?:찾아볼게요|확인해\s*볼게요|조회해\s*볼게요|진행할게요|시도해\s*볼게요|열어\s*볼게요|살펴볼게요|바꿔\s*볼게요))"
)


def is_unfulfilled_action_promise(text: str) -> bool:
    """도구 호출 없이 다음 조작을 예고만 하고 턴을 끝내는 응답인지 판별한다."""
    lines = [ln.strip() for ln in str(text or "").splitlines() if ln.strip()]
    if not lines:
        return False
    tail = " ".join(lines[-2:])[-160:]
    if _USER_PROMPT_REQUEST_RE.search(tail):
        return False
    return bool(_UNFULFILLED_PROMISE_RE.search(tail))


def _last_tool_user_in_control(task: AgentTask) -> bool:
    for msg in reversed(task.messages):
        if msg.get("role") == "user":
            break
        if msg.get("role") == "tool" and "USER_IN_CONTROL" in str(msg.get("content") or ""):
            return True
    return False


def _build_ambient_site_hint(task: AgentTask) -> str:
    """질문과 관련도가 높은 공식 사이트 URL·fast_tools·스킬 가이드 발췌를 짧게 조립한다."""
    latest_msg = (task.latest_user_message() or "").strip()
    prev_msg = (previous_user_message(task) or "").strip()
    combined = f"{prev_msg} {latest_msg}".strip()
    if not combined:
        return ""
    lines: List[str] = []
    try:
        from app.tools.campus_site_directory import CampusSiteDirectoryTool

        seen_site_ids: set[str] = set()
        sites = list(CampusSiteDirectoryTool.match_related_sites(combined, limit=3, min_score=10))
        for s in sites:
            seen_site_ids.add(str(s.get("site_id") or ""))
        for ps in CampusSiteDirectoryTool.sites_for_pinned_tools(list(task.pinned_tools or [])):
            sid = str(ps.get("site_id") or "")
            if sid and sid not in seen_site_ids:
                seen_site_ids.add(sid)
                sites.append(ps)
        for s in sites[:4]:
            entries = [
                f"{k}: {v}"
                for k, v in (s.get("entry_urls") or {}).items()
                if k != "메인" and v
            ][:3]
            extra = f" | 주요 경로: {', '.join(entries)}" if entries else ""
            tools = f" | 정형 도구: {', '.join(s['fast_tools'][:6])}" if s.get("fast_tools") else ""
            guide_tag = f" (read_site_guide('{s['site_id']}'))" if s.get("has_guide") else ""
            lines.append(f"- {s['name']}: {s['base_url']}{guide_tag}{extra}{tools}")
    except Exception as exc:
        logger.debug(f"[AGENT] ambient site match skipped: {exc}")
        seen_site_ids = set()
    try:
        excerpts = match_skill_excerpts(combined, max_guides=2, max_lines=2, boost_site_ids=seen_site_ids)
        for ex in excerpts:
            snippet = " / ".join(ex["lines"])
            if ex.get("site_id") == "portal" and re.search(r"M00\d{4}", snippet):
                snippet += ' | 온라인 열기: browser_open("https://erp.inu.ac.kr:8443/nx/#menu=<메뉴ID>", use_device=true) (답변에는 메뉴명과 https://erp.inu.ac.kr:8443/nx/ 안내)'
            lines.append(f"- [{ex['site_id']} 가이드 발췌] {snippet}")
    except Exception as exc:
        logger.debug(f"[AGENT] ambient skill match skipped: {exc}")
    if not lines:
        return ""
    hint = (
        "[관련 공식 사이트·가이드 자동 색인]\n"
        + "\n".join(lines)
        + "\n안내: 해당 화면·폼이 없다고 단정하거나 거절하기 전에 위 정형 도구·가이드·공식 URL을 확인하고, 안내 시 공식 URL을 함께 적으세요."
    )
    if len(hint) <= 1400:
        return hint
    header = "[관련 공식 사이트·가이드 자동 색인]\n"
    footer = "\n안내: 해당 화면·폼이 없다고 단정하거나 거절하기 전에 위 정형 도구·가이드·공식 URL을 확인하고, 안내 시 공식 URL을 함께 적으세요."
    kept: List[str] = []
    used = len(header) + len(footer)
    for ln in lines:
        add_len = len(ln) + (1 if kept else 0)
        if used + add_len > 1400:
            break
        kept.append(ln)
        used += add_len
    return header + "\n".join(kept) + footer if kept else ""


async def prepare_step_inputs(
    task: AgentTask,
    rt: RunContext,
    ls: LoopState,
    *,
    domain_tools: List[BaseTool],
    system_prompt: str,
    prompt_messages: List[Dict[str, Any]],
) -> tuple[List[Dict[str, Any]], List[Dict[str, Any]], bool]:
    """이번 스텝에 모델로 보낼 시스템 프롬프트·대화 이력·도구 스키마를 조립한다."""
    tool_schemas = (
        control_tool_schemas()
        + [search_notices_schema()]
        + ([search_knowledge_schema()] if knowledge_search_enabled() else [])
        + ([search_campus_web_schema()] if campus_search_enabled() else [])
        + browser_tool_schemas()
        + [t.get_schema() for t in domain_tools]
    )
    rt.offered_tools = {t["function"]["name"] for t in tool_schemas if t.get("function")}

    notes = [ls.route_hint_text]
    if ls.steps <= 1:
        ambient = _build_ambient_site_hint(task)
        if ambient:
            notes.append(ambient)
    if task.browser.get("refresh_pending"):
        goal = resolve_goal_question(task.messages)
        goal_line = f' 원래 사용자 요청 목표: "{goal}".' if goal else ""
        notes.append(
            "[작업 화면] 사용자가 브라우저를 직접 조작한 뒤 돌려줬습니다."
            f"{goal_line} 무엇을 할지 되묻지 말고 먼저 browser_read로 현재 화면을 읽은 뒤 원래 목표를 바로 이어서 진행하세요."
        )
    declined_pending = (
        task.declined_turn == _user_turn(task)
        and task.approved_mutations_turn != _user_turn(task)
    )
    if declined_pending:
        notes.append(
            "[실행 상태] 사용자가 이번 요청의 승인 카드를 취소(거절)했습니다. "
            "작업이 등록·예약·실행되었다고 말하지 말고, 취소되었음을 알린 뒤 바꿀 조건이 있는지 물어보세요."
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
    hold: bool,
    *,
    stream_chat_with_tools_fn: Callable[..., Any],
    chat_with_tools_fn: Callable[..., Any],
) -> AsyncGenerator[tuple[Optional[AgentStreamEvent], Optional[Dict[str, Any]], bool, List[str]], None]:
    """한 스텝의 모델 스트리밍 호출과 컨텍스트 초과 시 비스트리밍 폴백을 수행한다."""
    response = None
    streamed_content = False
    sanitizer = _TokenSanitizer()
    held: List[str] = []
    try:
        async for event_type, data in stream_chat_with_tools_fn(
            messages=messages, tools=tool_schemas, tool_choice="auto", temperature=0.1,
        ):
            if event_type == "thinking_chunk" and data:
                yield AgentStreamEvent(event_type="THINKING", thinking=data), None, streamed_content, held
            elif event_type == "content_chunk" and data:
                streamed_content = True
                visible = sanitizer.feed(data)
                if visible and hold:
                    held.append(visible)
                elif visible:
                    yield AgentStreamEvent(event_type="TOKEN", content=visible), None, streamed_content, held
            elif event_type == "done":
                response = data
        tail = sanitizer.flush()
        if tail and hold:
            held.append(tail)
        elif tail:
            yield AgentStreamEvent(event_type="TOKEN", content=tail), None, streamed_content, held
    except Exception as e:
        if (streamed_content and not hold) or "after retries" in str(e):
            raise RuntimeError(f"LLM 호출에 실패했습니다: {e}") from e
        logger.warning(f"[AGENT_TASK] streaming step failed: {e}; trying non-streaming")
        retry_msgs = messages
        streamed_content = False
        held = []
        if is_context_overflow_error(e):
            retry_msgs = compact_messages_to_budget(
                messages, tool_schemas, max_context_tokens=max(8192, int(settings.LLM_CONTEXT_WINDOW * 0.65))
            )
        try:
            response = await chat_with_tools_fn(
                messages=retry_msgs, tools=tool_schemas, tool_choice="auto", temperature=0.1,
            )
        except Exception as fb:
            raise RuntimeError(f"LLM 호출에 실패했습니다: {fb}") from fb
    yield None, (response or {}), streamed_content, held


def evaluate_no_tool_safety(
    task: AgentTask,
    ls: LoopState,
    content: str,
    held: List[str],
    streamed_content: bool,
    *,
    declined_pending: bool,
) -> tuple[bool, str, List[str], bool]:
    """도구 호출 없이 끝난 응답에서 깨진 제어 토큰, 거짓 완료, 프롬프트 유출만 검사한다."""
    if (_SPECIAL_TOKEN_RE.search(content) or _LEAKED_CALL_START_RE.search(content)) and not ls.retried_broken_call:
        logger.warning(f"[AGENT_TASK] broken tool call text in task={task.task_id}; retrying once")
        ls.retried_broken_call = True
        ls.retry_note = (
            "직전 응답에서 도구 호출 형식이 깨졌습니다. 필요한 도구를 올바른 형식으로 호출하거나 최종 답변만 쓰세요."
        )
        return True, content, held, streamed_content

    cleaned = _SPECIAL_TOKEN_RE.sub("", content).strip() if _SPECIAL_TOKEN_RE.search(content) else content

    failed_or_blocked = (
        _turn_auth_blocked(task)
        or _turn_has_only_errors(task)
        or _turn_has_failed_mutation(task)
    )
    if (declined_pending or failed_or_blocked) and is_false_completion_after_decline(cleaned):
        if not ls.retried_decline_guard:
            reason = "승인 요청이 취소" if declined_pending else "도구 실행이 실패했거나 실행되지 않"
            logger.warning(f"[AGENT_TASK] blocked false completion ({reason}) in task={task.task_id}; retrying")
            ls.retried_decline_guard = True
            ls.retry_note = (
                f"방금 작업은 {reason}았습니다. 절대 예약·등록·저장·완료되었다고 말하지 말고 "
                "실제 상태와 필요한 조치만 사실대로 안내하세요."
            )
            return True, cleaned, held, streamed_content
        fallback = (
            "요청하신 작업은 취소되어 실행되지 않았습니다. 조건을 바꿔서 다시 진행할까요?"
            if declined_pending
            else "요청하신 작업을 처리하지 못해 변경이나 예약이 이뤄지지 않았어요. 로그인 상태나 입력 조건을 확인한 뒤 다시 시도해 주세요."
        )
        return False, fallback, [], False

    if contains_prompt_leak(cleaned, user_message=task.latest_user_message()):
        logger.warning(f"[AGENT_TASK] blocked prompt leak in task={task.task_id}")
        return False, PROMPT_LEAK_REFUSAL, [], False

    if (
        not ls.retried_action_promise
        and not declined_pending
        and not failed_or_blocked
        and not _last_tool_user_in_control(task)
        and is_unfulfilled_action_promise(cleaned)
    ):
        logger.warning(f"[AGENT_TASK] unfulfilled action promise in task={task.task_id}; retrying once")
        ls.retried_action_promise = True
        ls.retry_note = (
            "직전 응답에서 도구를 호출하지 않고 다음 조작을 하겠다는 예고 문구만 출력해 작업이 멈췄습니다. "
            "같은 안내 문구를 반복하지 말고, 지금 필요한 도구를 바로 호출해 작업을 이어가세요."
        )
        return True, cleaned, held, streamed_content

    return False, cleaned, held, streamed_content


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
    """이번 스텝의 도구 호출 배치를 실행하고 루프 반복 가드·일시정지를 처리한다."""
    for idx, tc in enumerate(tool_calls):
        tc_name = tc["function"]["name"]
        tc_args = tc["function"].get("arguments") or {}
        call_sig = f"{tc_name}:{json.dumps(tc_args, sort_keys=True, ensure_ascii=False)}"
        ls.repeat_counts[call_sig] = ls.repeat_counts.get(call_sig, 0) + 1
        ls.consecutive_browser_steps = (
            ls.consecutive_browser_steps + 1 if tc_name in ("browser_type", "browser_click") else 0
        )

        if ls.repeat_counts[call_sig] >= 3 or ls.consecutive_browser_steps >= 10:
            logger.warning(
                f"[AGENT_TASK] loop guard triggered task={task.task_id} sig={call_sig[:120]} "
                f"repeats={ls.repeat_counts[call_sig]} browser_steps={ls.consecutive_browser_steps}"
            )
            task.turn_meta["loop_guard"] = True
            async for ev in finalize_fn(
                task,
                rt,
                note=(
                    "같은 도구나 화면 탐색이 반복되어 추가 시도를 멈췄습니다. "
                    "지금까지 확인된 사실과 사용자가 직접 확인할 수 있는 경로만 간결히 안내하세요."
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
            later_calls = tool_calls[idx + 1:]
            if outcome.pending.kind == "client_action" and later_calls:
                after_calls: List[Dict[str, Any]] = []
                skipped_legacy: List[Dict[str, Any]] = []
                for later in later_calls:
                    later_id = later["id"]
                    later_name = later["function"]["name"]
                    if _is_safe_parallel_server_readonly(later, rt):
                        sub_outcome = CallOutcome()
                        async for sub_ev in handle_call_fn(task, rt, later, sub_outcome):
                            yield sub_ev, False
                        if sub_outcome.pending is None:
                            after_calls.append({
                                "id": later_id,
                                "name": later_name,
                                "completed": True,
                                "content": sub_outcome.content or "{}",
                            })
                            continue
                        logger.warning(
                            f"[AGENT_TASK] sibling readonly call unexpectedly paused: tool={later_name} task={task.task_id}"
                        )
                    after_calls.append({"id": later_id, "name": later_name, "completed": False})
                    skipped_legacy.append({"id": later_id, "name": later_name})
                outcome.pending.payload["after_calls"] = after_calls
                outcome.pending.payload["skipped_call_ids"] = skipped_legacy
            else:
                outcome.pending.payload["skipped_call_ids"] = [
                    {"id": later["id"], "name": later["function"]["name"]} for later in later_calls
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
