"""
Agent Task Runtime: 서버가 소유하는 멀티턴 에이전트 루프

흐름
  start(message, task_id?) ─┐
                            ├─▶ _run_loop: LLM ↔ 도구 반복 (스텝/시간 예산 안에서)
  resume(task_id, event) ───┘        │
                                     ├─ 최종 답변 → completed
                                     └─ 인터럽트 → 상태 저장 후 스트림 종료
                                          · ask_user            → awaiting_user
                                          · request_confirmation → awaiting_confirmation
                                          · 단말기 액션 발송     → awaiting_action
"""
import asyncio
import json
import time
from typing import Any, AsyncGenerator, Dict, List, Optional
from uuid import uuid4

from app.agent.answer_review import stream_review_tokens
from app.agent.browser.controller import BROWSER_TOOL_NAMES
from app.agent.confirmation import (
    attach_confirmation_interrupt,
    build_intip_auth_required_events,
    build_job_confirmation,
    preflight_mutation_gate,
)
from app.agent.control_tools import (
    ASK_USER,
    DISCOVER_TOOLS,
    REQUEST_CONFIRMATION,
    SELF_SETTINGS_CHANGE_SUMMARY,
    SETTINGS_CHANGE_SUMMARY,
    UPDATE_PLAN,
    call_signature,
    describe_arguments,
    is_mutation_tool,
    self_settings_change_info,
    settings_change_title,
)
from app.agent.dates import today_kst
from app.agent.finalizer import finalize_without_tools_stream, settle_turn_text_plan, stream_review_lines
from app.agent.guards import (
    _EVIDENCE_ID_RE,
    _MenuPathGuard,
    _SPECIAL_TOKEN_RE,
    _TokenSanitizer,
    _UNCHECKED_NO_RE,
    _brief_for_broad_question,
    _broad_question_note,
    _check_menu_line,
    _fix_said_weekday_arg as _guards_fix_said_weekday_arg,
    _norm_menu,
    _parse_leaked_calls,
    _weekday_premise_note as _guards_weekday_premise_note,
    _with_today_weekday as _guards_with_today_weekday,
)
from app.agent.interrupts import (
    apply_confirmation,
    close_pending,
    pause_task,
    resolve_pending_with_message,
)
from app.agent.campus_search import (
    SEARCH_CAMPUS_WEB,
    campus_search_enabled,
    prefetch_campus_web,
    search_campus_web,
)
from app.agent.knowledge_search import (
    SEARCH_KNOWLEDGE,
    knowledge_search_enabled,
    prefetch_knowledge,
    search_knowledge,
)
from app.agent.loop_step import (
    LoopState,
    evaluate_no_tool_guards,
    has_tool_call_date_mismatch,
    prepare_step_inputs,
    run_tool_batch,
    stream_model_step,
)
from app.agent.notice_search import SEARCH_NOTICES, search_notices
from app.agent.output_guard import is_prompt_leak_attempt, sanitize_user_facing_text
from app.agent.playbook import extract_playbook_from_task, playbook_store
from app.agent.policy import (
    has_date_reference,
    is_factual_campus_query,
    is_pure_chitchat_or_meta,
    should_prefetch_knowledge,
    tool_auth_kind,
)
from app.agent.prompts import build_agent_system_prompt
from app.agent.state import AgentTask, PendingInterrupt, strip_secrets
from app.agent.store import agent_task_store
from app.agent.telemetry import build_implicit_signal_coro, load_memory_hints, record_turn
from app.agent.tool_execution import (
    execute_browser_tool,
    execute_domain_tool,
    handle_builtin_search,
    handle_control_call,
    resolve_action_result,
)
from app.agent.tool_selector import (
    _closest_mutation_tool,
    _followup_search_args,
    _hidden_legacy_tools,
    apply_source_tier,
    retrieval_query,
    select_tools_for_turn,
    source_prompt_note,
)
from app.agent.turn_context import (
    KNOWLEDGE_RESULT_CHARS,
    CallOutcome,
    RunContext,
    _apply_browser_handback,
    _extract_anonymized_academic_context,
    _extract_inuchat_history,
    _has_prior_turn_evidence,
    _has_user_token,
    _looked_up_this_turn,
    _needs_missing_device,
    _no_device_result,
    _opened_page_this_turn,
    _truncate,
    _turn_auth_blocked,
    _turn_evidence,
    _user_turn,
    assign_call_ids,
    build_run_context,
    combined_prefetched_evidence,
    should_review_answer,
    task_source,
)
from app.core.config import settings
from app.core.logging import logger
from app.llm.client import llm_client
from app.llm.schemas import AgentStreamEvent, ChatRequest
from app.orchestrator.prompts import classify_out_of_scope, get_out_of_scope_refusal_message
from app.orchestrator.retriever import tool_retriever
from app.tools.agent_job_tool import SCHEDULE_AGENT_JOB
from app.tools.base import BaseTool
from app.tools.registry import tool_registry

__all__ = [
    "AgentRuntime",
    "agent_runtime",
    "RunContext",
    "CallOutcome",
    "build_run_context",
    "task_source",
    "_apply_browser_handback",
    "_truncate",
    "_closest_mutation_tool",
    "_MenuPathGuard",
    "_TokenSanitizer",
    "_check_menu_line",
    "_norm_menu",
    "_has_user_token",
    "_hidden_legacy_tools",
    "_extract_anonymized_academic_context",
    "_extract_inuchat_history",
    "_EVIDENCE_ID_RE",
    "_UNCHECKED_NO_RE",
    "_brief_for_broad_question",
    "_broad_question_note",
    "_followup_search_args",
    "KNOWLEDGE_RESULT_CHARS",
]

MAX_STEPS_PER_RUN = 16
MAX_STEPS_TOTAL = 60
RUN_TIME_BUDGET_SECONDS = 150
MAX_PROMPT_MESSAGES = 60
MAX_STORED_MESSAGES = 120
OLD_TOOL_RESULT_CHARS = 800


def _weekday_premise_note(task: AgentTask) -> str:
    return _guards_weekday_premise_note(task, today_fn=today_kst)


def _with_today_weekday(schema: Dict[str, Any]) -> Dict[str, Any]:
    return _guards_with_today_weekday(schema, today_fn=today_kst)


def _fix_said_weekday_arg(task: AgentTask, args: Dict[str, Any]) -> Dict[str, Any]:
    return _guards_fix_said_weekday_arg(task, args, today_fn=today_kst)


def _close_dangling_tool_calls(task: AgentTask) -> None:
    """중단 시 응답이 없는 assistant.tool_calls에 취소 tool 결과를 채워 다음 턴 API 오류를 막는다."""
    msgs = task.messages
    if not msgs:
        return
    answered_ids = set()
    idx = len(msgs) - 1
    while idx >= 0 and msgs[idx].get("role") == "tool":
        tc_id = msgs[idx].get("tool_call_id")
        if tc_id:
            answered_ids.add(tc_id)
        idx -= 1
    if idx < 0:
        return
    tail_msg = msgs[idx]
    if tail_msg.get("role") != "assistant":
        return
    tool_calls = tail_msg.get("tool_calls") or []
    for tc in tool_calls:
        tc_id = tc.get("id")
        if not tc_id or tc_id in answered_ids:
            continue
        msgs.append({
            "role": "tool",
            "tool_call_id": tc_id,
            "name": (tc.get("function") or {}).get("name", ""),
            "content": json.dumps(
                {"cancelled": True, "reason": "사용자가 요청을 중단했습니다."},
                ensure_ascii=False,
            ),
        })


class AgentRuntime:
    def __init__(self) -> None:
        self._background: set = set()
        self._bg_semaphore: Optional[asyncio.Semaphore] = None

    async def start(
        self,
        request: ChatRequest,
        task_id: Optional[str] = None,
    ) -> AsyncGenerator[AgentStreamEvent, None]:
        """새 요청 또는 기존 Task에 이어지는 사용자 메시지."""
        rt = build_run_context(request.client, request.client_context, request.message)
        locked_id: Optional[str] = None
        task: Optional[AgentTask] = None

        try:
            if task_id:
                if not await agent_task_store.acquire_lock(task_id):
                    yield AgentStreamEvent(event_type="ERROR", error="이전 요청을 아직 처리하고 있어요. 잠시 후 다시 시도해 주세요.")
                    yield AgentStreamEvent(event_type="DONE")
                    return
                locked_id = task_id
                task = await agent_task_store.load(task_id)

            out_of_scope = classify_out_of_scope(request.message) if task is None else None
            if out_of_scope is not None:
                yield AgentStreamEvent(event_type="TOKEN", content=get_out_of_scope_refusal_message(out_of_scope))
                yield AgentStreamEvent(event_type="DONE")
                return

            is_new = task is None
            if task is None:
                task = AgentTask(client=request.client)
                for h in (request.history or [])[-6:]:
                    role = getattr(h, "role", None)
                    content = getattr(h, "content", None)
                    if role in ("user", "assistant") and content:
                        task.messages.append({"role": role, "content": content})
                if locked_id is not None and locked_id != task.task_id:
                    await agent_task_store.release_lock(locked_id)
                    locked_id = None

            if locked_id is None:
                if not await agent_task_store.acquire_lock(task.task_id):
                    yield AgentStreamEvent(event_type="ERROR", error="이전 요청을 아직 처리하고 있어요. 잠시 후 다시 시도해 주세요.")
                    yield AgentStreamEvent(event_type="DONE")
                    return
                locked_id = task.task_id

            task.client = request.client
            task.client_context = strip_secrets(rt.client_context)
            task.status = "running"
            _apply_browser_handback(task, rt.client_context)
            yield self._task_event(task)

            if not is_new and task.pending is not None:
                self._resolve_pending_with_message(task, request.message)
            else:
                if not is_new:
                    build_implicit_signal_coro(task, request.message, self._spawn)
                task.messages.append({"role": "user", "content": request.message})
                task.turn_count += 1
                task.browser_trace.clear()
                task.injected_playbooks.clear()
                task.turn_meta = {"started": time.time()}

            async for ev in self._run_loop(task, rt):
                yield ev
        except asyncio.CancelledError:
            if task is not None:
                _close_dangling_tool_calls(task)
                if task.pending is not None:
                    task.pending = None
                if task.status == "running":
                    task.status = "failed"
                try:
                    await agent_task_store.save(task)
                except Exception as save_err:
                    logger.debug(f"[AGENT_TASK] cancel save failed: {save_err}")
            raise
        except Exception as e:
            logger.error(f"[AGENT_TASK_ERROR] task={task.task_id if task else task_id} {e}", exc_info=True)
            if task is not None:
                task.status = "failed"
                await agent_task_store.save(task)
            yield AgentStreamEvent(
                event_type="ERROR",
                error="일시적인 처리 오류가 발생했어요. 잠시 후 다시 시도해 주세요.",
                task_id=task.task_id if task else task_id,
            )
            yield AgentStreamEvent(event_type="DONE")
        finally:
            if locked_id is not None:
                await agent_task_store.release_lock(locked_id)

    async def resume(
        self,
        task_id: str,
        kind: str,
        *,
        client: str = "WEB",
        client_context: Optional[Dict[str, Any]] = None,
        answer: Optional[str] = None,
        approved: Optional[bool] = None,
        action_id: Optional[str] = None,
        success: Optional[bool] = None,
        data: Any = None,
        error_code: Optional[str] = None,
        error_message: Optional[str] = None,
    ) -> AsyncGenerator[AgentStreamEvent, None]:
        """대기 중인 인터럽트에 대한 응답으로 Task를 재개."""
        if not await agent_task_store.acquire_lock(task_id):
            yield AgentStreamEvent(event_type="ERROR", task_id=task_id, error="이미 처리 중인 응답이에요.")
            yield AgentStreamEvent(event_type="DONE")
            return

        task: Optional[AgentTask] = None
        try:
            task = await agent_task_store.load(task_id)
            if task is None:
                yield AgentStreamEvent(event_type="ERROR", error="작업이 만료됐거나 존재하지 않아요. 다시 요청해 주세요.")
                yield AgentStreamEvent(event_type="DONE")
                return
            if task.pending is None or task.pending.kind != kind:
                yield AgentStreamEvent(
                    event_type="ERROR", task_id=task.task_id,
                    error=f"이 작업은 지금 '{kind}' 응답을 기다리고 있지 않아요. (현재 상태: {task.status})",
                )
                yield AgentStreamEvent(event_type="DONE")
                return
            if kind == "client_action" and action_id and task.pending.payload.get("action_id") != action_id:
                yield AgentStreamEvent(event_type="ERROR", task_id=task.task_id, error="대기 중인 단말기 작업과 결과가 일치하지 않아요.")
                yield AgentStreamEvent(event_type="DONE")
                return

            rt = build_run_context(client or task.client, {**task.client_context, **(client_context or {})}, task.latest_user_message())
            task.client_context = strip_secrets(rt.client_context)
            task.status = "running"
            yield self._task_event(task)

            if kind == "user_input":
                self._close_pending(task, json.dumps({"answer": (answer or "").strip()}, ensure_ascii=False))
            elif kind == "confirmation":
                async for ev in self._apply_confirmation(task, rt, bool(approved)):
                    yield ev
                if task.status != "running":
                    return
            elif kind == "client_action":
                for ev in self._apply_action_result(task, rt, success, data, error_code, error_message):
                    yield ev

            async for ev in self._run_loop(task, rt):
                yield ev
        except asyncio.CancelledError:
            if task is not None:
                _close_dangling_tool_calls(task)
                if task.pending is not None:
                    task.pending = None
                if task.status == "running":
                    task.status = "failed"
                try:
                    await agent_task_store.save(task)
                except Exception as save_err:
                    logger.debug(f"[AGENT_TASK] cancel save failed on resume: {save_err}")
            raise
        except Exception as e:
            logger.error(f"[AGENT_TASK_RESUME_ERROR] task={task.task_id if task else task_id} {e}", exc_info=True)
            if task is not None:
                task.status = "failed"
                await agent_task_store.save(task)
            yield AgentStreamEvent(
                event_type="ERROR",
                error="일시적인 처리 오류가 발생했어요. 잠시 후 다시 시도해 주세요.",
                task_id=task.task_id if task else task_id,
            )
            yield AgentStreamEvent(event_type="DONE")
        finally:
            await agent_task_store.release_lock(task_id)

    async def _run_loop(self, task: AgentTask, rt: RunContext) -> AsyncGenerator[AgentStreamEvent, None]:
        ls = LoopState()
        latest_user = task.latest_user_message()
        has_prior_evidence = _has_prior_turn_evidence(task)
        should_prefetch = should_prefetch_knowledge(latest_user, has_prior_evidence)
        can_prefetch_knowledge = (
            not rt.prefetched_knowledge_hit
            and knowledge_search_enabled()
            and settings.KNOWLEDGE_PREFETCH_ENABLED
            and should_prefetch
        )
        can_prefetch_campus = (
            not rt.prefetched_campus_web_hit
            and campus_search_enabled()
            and settings.CAMPUS_SEARCH_PREFETCH_ENABLED
            and should_prefetch
        )
        if can_prefetch_knowledge or can_prefetch_campus:
            async def _noop_prefetch() -> Optional[str]:
                return None

            hints_text, prefetched_raw, prefetched_campus_raw = await asyncio.gather(
                load_memory_hints(task, self._retrieval_query(task)),
                (
                    prefetch_knowledge(
                        latest_user,
                        limit=settings.KNOWLEDGE_PREFETCH_LIMIT,
                        timeout=settings.KNOWLEDGE_PREFETCH_TIMEOUT,
                        context={"inuchat_history": _extract_inuchat_history(task), "session_id": task.task_id},
                    )
                    if can_prefetch_knowledge
                    else _noop_prefetch()
                ),
                (
                    prefetch_campus_web(
                        latest_user,
                        limit=settings.CAMPUS_SEARCH_PREFETCH_LIMIT,
                        timeout=settings.CAMPUS_SEARCH_PREFETCH_TIMEOUT,
                        min_score=settings.CAMPUS_SEARCH_PREFETCH_MIN_SCORE,
                    )
                    if can_prefetch_campus
                    else _noop_prefetch()
                ),
            )
            ls.playbook_hint_text = hints_text
            if prefetched_raw:
                rt.prefetched_knowledge = _truncate(prefetched_raw, KNOWLEDGE_RESULT_CHARS)
                rt.prefetched_knowledge_hit = True
                rt.used_knowledge = True
                yield AgentStreamEvent(
                    event_type="STATUS",
                    status_id=f"prefetch_{uuid4().hex[:8]}",
                    status_title="학교 공식 자료 확인 완료",
                    status_category="INU_AI_KNOWLEDGE",
                    status_state="completed",
                )
            if prefetched_campus_raw:
                rt.prefetched_campus_web = _truncate(prefetched_campus_raw, KNOWLEDGE_RESULT_CHARS)
                rt.prefetched_campus_web_hit = True
                yield AgentStreamEvent(
                    event_type="STATUS",
                    status_id=f"prefetch_campus_{uuid4().hex[:8]}",
                    status_title="교내 사이트 통합검색 완료",
                    status_category="CAMPUS_SEARCH",
                    status_state="completed",
                )
        else:
            ls.playbook_hint_text = await load_memory_hints(task, self._retrieval_query(task))

        while True:
            over_budget = (
                ls.steps >= MAX_STEPS_PER_RUN
                or task.step_count >= MAX_STEPS_TOTAL
                or time.monotonic() - rt.started_at > RUN_TIME_BUDGET_SECONDS
            )
            if over_budget:
                async for ev in self._finalize_without_tools(
                    task, rt,
                    note=(
                        "작업 단계 한도에 도달했습니다. 지금까지 확인한 내용과 아직 못 한 일을 정리하고, "
                        "계속 진행할지 사용자에게 물어보는 문장으로 끝내세요."
                    ),
                ):
                    yield ev
                return

            domain_tools = await self._select_tools(task, rt)
            messages, tool_schemas, declined_pending = await prepare_step_inputs(
                task, rt, ls,
                domain_tools=domain_tools,
                system_prompt=self._system_prompt(task, rt),
                prompt_messages=self._prompt_messages(task),
                weekday_premise_fn=_weekday_premise_note,
                with_today_weekday_fn=_with_today_weekday,
            )
            evidence = _turn_evidence(task, rt)
            has_evidence = bool(evidence.strip())
            followup_hold = not ls.retried_unchecked_no and _user_turn(task) > 1 and not has_evidence
            has_prefetched = rt.prefetched_knowledge_hit or rt.prefetched_campus_web_hit
            absence_hold = (
                not ls.checked_absence
                and (_looked_up_this_turn(task) or has_prefetched)
                and not _opened_page_this_turn(task)
                and not _turn_auth_blocked(task)
            )
            guard_hold = declined_pending or is_prompt_leak_attempt(task.latest_user_message())
            zero_tool_hold = (
                not ls.retried_zero_tool_fact
                and not has_evidence
                and (
                    (settings.DEFAULT_DENY_UNGROUNDED_ENABLED and not is_pure_chitchat_or_meta(task.latest_user_message()))
                    or is_factual_campus_query(task.latest_user_message())
                )
            )
            date_hold = not ls.retried_date_mismatch and has_date_reference(task.latest_user_message())
            hold = followup_hold or absence_hold or guard_hold or zero_tool_hold or date_hold
            review = should_review_answer(task, rt, declined_pending=declined_pending)

            response: Dict[str, Any] = {}
            streamed_content = False
            held: List[str] = []
            async for ev, resp, s_flag, h_buf in stream_model_step(
                messages, tool_schemas, evidence, hold, review,
                stream_chat_with_tools_fn=llm_client.stream_chat_with_tools,
                chat_with_tools_fn=llm_client.chat_with_tools,
            ):
                if ev:
                    yield ev
                if resp is not None:
                    response, streamed_content, held = resp, s_flag, h_buf

            ls.steps += 1
            task.step_count += 1
            content = str(response.get("content") or "")
            tool_calls = assign_call_ids(response)
            if not tool_calls and "call:" in content:
                valid = {t["function"]["name"] for t in tool_schemas if t.get("function")}
                leaked, prefix = _parse_leaked_calls(content, valid)
                if leaked:
                    logger.warning(f"[AGENT_TASK] recovered {len(leaked)} tool call(s) written as text in task={task.task_id}")
                    tool_calls = assign_call_ids({"tool_calls": leaked})
                    content = prefix

            logger.info(
                f"[AGENT_TASK_STEP] task={task.task_id} step={task.step_count} "
                f"calls={[tc['function']['name'] for tc in tool_calls]}"
            )

            if not tool_calls:
                should_retry, content, forced_calls, held, streamed_content = evaluate_no_tool_guards(
                    task, ls, content, held, streamed_content,
                    followup_hold=followup_hold, absence_hold=absence_hold,
                    declined_pending=declined_pending, zero_tool_hold=zero_tool_hold, date_hold=date_hold,
                    assign_call_ids_fn=assign_call_ids,
                    has_prior_evidence=has_prior_evidence,
                )
                if should_retry:
                    continue
                if forced_calls:
                    tool_calls = forced_calls
            else:
                content = _SPECIAL_TOKEN_RE.sub("", content).strip() if _SPECIAL_TOKEN_RE.search(content) else content
                if not ls.retried_date_mismatch and has_tool_call_date_mismatch(task, ls, tool_calls):
                    continue

            if hold and held and not review:
                out_held = "".join(held) if tool_calls else sanitize_user_facing_text("".join(held))
                if out_held:
                    yield AgentStreamEvent(event_type="TOKEN", content=out_held)
            if review and tool_calls and held:
                yield AgentStreamEvent(event_type="TOKEN", content="".join(held))

            if review and not tool_calls and content.strip():
                status_id = f"review_{uuid4().hex[:8]}"
                yield AgentStreamEvent(event_type="STATUS", status_id=status_id, status_title="답변을 학칙 근거와 대조하는 중...",
                                       status_category="INU_AI_KNOWLEDGE", status_state="running")
                draft, shown_lines = content, []
                task.turn_meta["draft_len"] = len(draft)
                async for line in self._stream_review(task, draft, shown_lines, rt=rt):
                    yield AgentStreamEvent(event_type="TOKEN", content=line)
                if shown_lines:
                    content, streamed_content = "".join(shown_lines).strip(), True
                else:
                    content, streamed_content = _EVIDENCE_ID_RE.sub("", _SPECIAL_TOKEN_RE.sub("", draft)).strip(), False
                yield AgentStreamEvent(event_type="STATUS", status_id=status_id, status_title="답변 검토 완료",
                                       status_category="INU_AI_KNOWLEDGE", status_state="completed")

            if not tool_calls:
                async for ev in self._finish_turn_text(task, rt, content, streamed_content):
                    yield ev
                return

            task.messages.append({
                "role": "assistant", "content": content or None,
                "tool_calls": [
                    {
                        "id": tc["id"], "type": "function",
                        "function": {"name": tc["function"]["name"], "arguments": json.dumps(tc["function"].get("arguments") or {}, ensure_ascii=False)},
                    }
                    for tc in tool_calls
                ],
            })

            async for ev, should_return in run_tool_batch(
                task, rt, ls, tool_calls,
                handle_call_fn=self._handle_call,
                pause_fn=self._pause,
                finalize_fn=self._finalize_without_tools,
            ):
                if ev:
                    yield ev
                if should_return:
                    return
            await agent_task_store.save(task)

    async def _finish_turn_text(
        self, task: AgentTask, rt: RunContext, content: str, streamed_content: bool
    ) -> AsyncGenerator[AgentStreamEvent, None]:
        settled, events = settle_turn_text_plan(task, content, streamed_content)
        for ev in events:
            yield ev
        if settled.strip():
            async for ev in self._complete(task):
                yield ev
            return
        async for ev in self._finalize_without_tools(task, rt, note="지금까지 확인한 결과로 사용자에게 최종 답변을 작성하세요."):
            yield ev

    # ------------------------------------------------------------------ #
    # 도구 호출 처리
    # ------------------------------------------------------------------ #
    async def _handle_control_call(
        self, task: AgentTask, rt: RunContext, tc: Dict[str, Any], name: str, args: Dict[str, Any], outcome: CallOutcome
    ) -> AsyncGenerator[AgentStreamEvent, None]:
        async for ev in handle_control_call(
            task, rt, tc, name, args, outcome,
            browser_tool_names=BROWSER_TOOL_NAMES,
            preflight_fn=self._preflight_mutation_gate,
            execute_browser_fn=self._execute_browser,
            request_confirmation_fn=self._request_confirmation,
        ):
            yield ev

    async def _handle_call(
        self, task: AgentTask, rt: RunContext, tc: Dict[str, Any], outcome: CallOutcome,
    ) -> AsyncGenerator[AgentStreamEvent, None]:
        name = tc["function"]["name"]
        args = tc["function"].get("arguments") or {}
        if not isinstance(args, dict):
            args = {"query": str(args)}

        if name in (UPDATE_PLAN, ASK_USER, REQUEST_CONFIRMATION, DISCOVER_TOOLS):
            async for ev in self._handle_control_call(task, rt, tc, name, args, outcome):
                yield ev
            return

        if name in BROWSER_TOOL_NAMES:
            async for ev in self._execute_browser(task, rt, name, args, tc["id"], outcome):
                yield ev
            return

        if name in (SEARCH_NOTICES, SEARCH_KNOWLEDGE, SEARCH_CAMPUS_WEB):
            async for ev in handle_builtin_search(
                task, rt, tc, name, args, outcome,
                search_notices_fn=search_notices,
                search_knowledge_fn=search_knowledge,
                search_campus_web_fn=search_campus_web,
            ):
                yield ev
            return

        tool = tool_registry.get_tool(name) if name not in _hidden_legacy_tools() else None
        if tool is not None and tool.name != name and tool.name not in rt.offered_tools:
            logger.warning(f"[AGENT] tool '{name}' resolved to unoffered '{tool.name}'; rejecting")
            tool = None
        if tool is None:
            outcome.content = json.dumps({"error": f"'{name}' 도구가 없습니다. 제공된 도구 목록에서 고르세요."}, ensure_ascii=False)
            return

        if tool.name.startswith("api_") and tool_auth_kind(tool.name, tool) == "intip" and not rt.exec_context.get("auth"):
            for ev in build_intip_auth_required_events(task, rt, tool.name, outcome):
                yield ev
            return

        if tool.name == SCHEDULE_AGENT_JOB and call_signature(tool.name, args) not in task.approved_signatures:
            gate_events = self._preflight_mutation_gate(task, rt, tool.name, args, tool, outcome)
            if gate_events is not None:
                for ev in gate_events:
                    yield ev
                return
            self._request_job_confirmation(
                task,
                outcome,
                tc["id"],
                tool,
                args,
                has_intip_token=bool(rt.exec_context.get("auth")),
            )
            return

        if is_mutation_tool(tool, args, autonomy_level=rt.autonomy_level) and _needs_missing_device(rt, tool):
            outcome.content = _no_device_result()
            return

        if is_mutation_tool(tool, args, autonomy_level=rt.autonomy_level) and call_signature(tool.name, args) not in task.approved_signatures:
            gate_events = self._preflight_mutation_gate(task, rt, tool.name, args, tool, outcome)
            if gate_events is not None:
                for ev in gate_events:
                    yield ev
                return
            rule = getattr(tool, "rule", None)
            settings_title = settings_change_title(tool, args)
            self_info = self_settings_change_info(tool, args)
            self_title = self_info[0] if self_info is not None else None
            self._request_confirmation(
                task, outcome, tc["id"], tool.name, tool.name, args,
                title=getattr(rule, "title", None) or settings_title or self_title or tool.name,
                summary=getattr(rule, "confirmation_message", None)
                or (
                    SETTINGS_CHANGE_SUMMARY
                    if settings_title
                    else (SELF_SETTINGS_CHANGE_SUMMARY if self_title else "학교 시스템에 변경 사항이 저장돼요.")
                ),
                details=describe_arguments(tool, args),
                direct=True,
            )
            return

        async for ev in self._execute_domain_tool(task, rt, tool, args, tc["id"], outcome):
            yield ev
        executed_sig = call_signature(tool.name, args)
        if outcome.pending is None and executed_sig in task.approved_signatures:
            task.approved_signatures.remove(executed_sig)

    def _request_job_confirmation(
        self,
        task: AgentTask,
        outcome: CallOutcome,
        tool_call_id: str,
        tool: BaseTool,
        args: Dict[str, Any],
        *,
        has_intip_token: bool = True,
    ) -> None:
        build_job_confirmation(
            task,
            outcome,
            tool_call_id,
            tool,
            args,
            has_intip_token=has_intip_token,
        )

    def _request_confirmation(
        self,
        task: AgentTask,
        outcome: CallOutcome,
        tool_call_id: str,
        call_name: str,
        bound_name: str,
        bound_args: Dict[str, Any],
        *,
        title: str,
        summary: str,
        details: Any,
        direct: bool,
    ) -> None:
        attach_confirmation_interrupt(
            task, outcome, tool_call_id, call_name, bound_name, bound_args,
            title=title, summary=summary, details=details, direct=direct,
        )

    async def _execute_browser(
        self,
        task: AgentTask,
        rt: RunContext,
        name: str,
        args: Dict[str, Any],
        tool_call_id: str,
        outcome: CallOutcome,
        approved: bool = False,
    ) -> AsyncGenerator[AgentStreamEvent, None]:
        async for ev in execute_browser_tool(
            task, rt, name, args, tool_call_id, outcome,
            approved=approved, request_confirmation_fn=self._request_confirmation,
        ):
            yield ev

    async def _execute_domain_tool(
        self,
        task: AgentTask,
        rt: RunContext,
        tool: BaseTool,
        args: Dict[str, Any],
        tool_call_id: str,
        outcome: CallOutcome,
        approved: bool = False,
    ) -> AsyncGenerator[AgentStreamEvent, None]:
        async for ev in execute_domain_tool(
            task, rt, tool, _fix_said_weekday_arg(task, args), tool_call_id, outcome, approved=approved
        ):
            yield ev

    # ------------------------------------------------------------------ #
    # 인터럽트: 일시정지 / 해소
    # ------------------------------------------------------------------ #
    async def _pause(self, task: AgentTask, outcome: CallOutcome) -> AsyncGenerator[AgentStreamEvent, None]:
        async for ev in pause_task(task, outcome, task_event_fn=self._task_event):
            yield ev

    def _close_pending(self, task: AgentTask, content: str) -> None:
        close_pending(task, content)

    def _resolve_pending_with_message(self, task: AgentTask, message: str) -> None:
        resolve_pending_with_message(task, message)

    async def _apply_confirmation(
        self, task: AgentTask, rt: RunContext, approved: bool,
    ) -> AsyncGenerator[AgentStreamEvent, None]:
        async for ev in apply_confirmation(
            task, rt, approved,
            execute_browser_fn=self._execute_browser,
            execute_domain_fn=self._execute_domain_tool,
            pause_fn=self._pause,
        ):
            yield ev

    def _preflight_mutation_gate(
        self, task: AgentTask, rt: RunContext, tool_name: str, args: Dict[str, Any], tool: Optional[BaseTool], outcome: CallOutcome,
    ) -> Optional[List[AgentStreamEvent]]:
        return preflight_mutation_gate(task, rt, tool_name, args, tool, outcome)

    def _apply_action_result(
        self, task: AgentTask, rt: RunContext, success: Optional[bool], data: Any, error_code: Optional[str], error_message: Optional[str],
    ) -> List[AgentStreamEvent]:
        events, content = resolve_action_result(task, rt, success, data, error_code, error_message)
        self._close_pending(task, content)
        return events

    # ------------------------------------------------------------------ #
    # 마무리 및 백그라운드 태스크
    # ------------------------------------------------------------------ #
    async def _stream_review(self, task: AgentTask, draft: str, shown: List[str], rt: Optional[RunContext] = None):
        async for line in stream_review_lines(
            task,
            draft,
            shown,
            review_tokens_fn=stream_review_tokens,
            extra_evidence=combined_prefetched_evidence(rt),
            rt=rt,
        ):
            yield line

    async def _finalize_without_tools(self, task: AgentTask, rt: RunContext, note: str) -> AsyncGenerator[AgentStreamEvent, None]:
        async for ev in finalize_without_tools_stream(
            task,
            self._system_prompt(task, rt),
            self._prompt_messages(task),
            note,
            stream_chat_fn=llm_client.stream_chat,
            extra_evidence=combined_prefetched_evidence(rt),
        ):
            yield ev
        async for ev in self._complete(task):
            yield ev

    async def _complete(self, task: AgentTask) -> AsyncGenerator[AgentStreamEvent, None]:
        task.status = "completed"
        task.pending = None
        if not settings.ROUTE_MEMORY_V2:
            try:
                pb = extract_playbook_from_task(task) if task_source(task) == "prod" else None
                if pb is not None:
                    await playbook_store.record_success(pb)
            except Exception as e:
                logger.warning(f"[AGENT_TASK] playbook save failed: {e}")
        self._spawn(record_turn(task.model_copy(deep=True)))
        if len(task.messages) > MAX_STORED_MESSAGES:
            task.messages = self._trim_to_user_boundary(task.messages[-MAX_STORED_MESSAGES:])
        await agent_task_store.save(task)
        yield self._task_event(task)
        yield AgentStreamEvent(event_type="DONE")

    def _get_bg_semaphore(self) -> asyncio.Semaphore:
        if self._bg_semaphore is None:
            self._bg_semaphore = asyncio.Semaphore(32)
        return self._bg_semaphore

    def _spawn(self, coro) -> None:
        if len(self._background) >= 128:
            coro.close()
            logger.warning("[AGENT_TASK] background queue full; dropping non-critical turn record")
            return
        sem = self._get_bg_semaphore()

        async def _guarded():
            async with sem:
                await coro

        t = asyncio.create_task(_guarded())
        self._background.add(t)
        t.add_done_callback(self._background.discard)

    async def shutdown(self, timeout: float = 10.0) -> None:
        if not self._background:
            return
        pending = list(self._background)
        logger.info(f"[AGENT_TASK] draining {len(pending)} background tasks...")
        _, still_pending = await asyncio.wait(pending, timeout=timeout)
        if still_pending:
            for task in still_pending:
                task.cancel()
            await asyncio.gather(*still_pending, return_exceptions=True)

    async def _select_tools(self, task: AgentTask, rt: RunContext) -> List[BaseTool]:
        return await select_tools_for_turn(task, rt, retriever=tool_retriever)

    def _source_prompt_note(self, task: AgentTask) -> str:
        return source_prompt_note(task)

    def _apply_source_tier(
        self,
        task: AgentTask,
        tool_name: str,
        text: str,
        *,
        has_intip_token: bool = True,
    ) -> str:
        return apply_source_tier(task, tool_name, text, has_intip_token=has_intip_token)

    @staticmethod
    def _retrieval_query(task: AgentTask) -> str:
        return retrieval_query(task)

    @staticmethod
    def _trim_to_user_boundary(messages: List[Dict[str, Any]]) -> List[Dict[str, Any]]:
        for i, m in enumerate(messages):
            if m.get("role") == "user":
                return messages[i:]
        return messages

    def _prompt_messages(self, task: AgentTask) -> List[Dict[str, Any]]:
        msgs = self._trim_to_user_boundary(task.messages[-MAX_PROMPT_MESSAGES:])
        cutoff = len(msgs) - 20
        out = []
        for i, m in enumerate(msgs):
            if i < cutoff and m.get("role") == "tool" and isinstance(m.get("content"), str):
                m = {**m, "content": _truncate(m["content"], OLD_TOOL_RESULT_CHARS)}
            out.append(m)
        return out

    @staticmethod
    def _system_prompt(task: AgentTask, rt: RunContext) -> str:
        return build_agent_system_prompt(
            rt.client,
            rt.has_action_runner,
            browser_mode=(
                "client" if rt.browser_caps.client_actions else "snapshot" if rt.browser_caps.snapshot else "server"
            ),
            current_url=task.browser.get("url"),
            profile_summary=rt.client_context.get("agentProfileSummary"),
        )

    @staticmethod
    def _task_event(task: AgentTask) -> AgentStreamEvent:
        return AgentStreamEvent(
            event_type="TASK",
            task_id=task.task_id,
            task_status=task.status,
            plan=task.plan or None,
        )


agent_runtime = AgentRuntime()
