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

모든 인터럽트는 같은 방식으로 재개됩니다: 대기 중이던 tool_call에 결과(tool 메시지)를 붙이고 루프를 이어서 돌립니다.
도메인 도구 실행은 기존 엔진의 _execute_tool을 재사용합니다(카드 생성, 단말기 액션 발송, 슬롯 검증 포함).
"""
from typing import Any, AsyncGenerator, Dict, List, Optional
from dataclasses import dataclass, field
import json
import re
import time
from uuid import uuid4

from app.agent.control_tools import (
    ASK_USER,
    CONTROL_TOOL_NAMES,
    REQUEST_CONFIRMATION,
    UPDATE_PLAN,
    call_signature,
    control_tool_schemas,
    describe_arguments,
    is_mutation_tool,
    normalize_options,
    normalize_plan,
)
from app.agent.prompts import build_agent_system_prompt
from app.agent.state import (
    AWAITING_STATUS_BY_KIND,
    AgentTask,
    PendingInterrupt,
    strip_secrets,
)
from app.agent.store import agent_task_store
from app.core.anonymizer import sanitize_text
from app.core.logging import logger
from app.core.ssv_parser import normalize_action_callback_data
from app.llm.client import llm_client
from app.llm.schemas import (
    AgentStreamEvent,
    AskUserPayload,
    ChatRequest,
    ConfirmationDetail,
    ConfirmationPayload,
    PlanItemPayload,
)
from app.orchestrator.card_synthesizer import CardSynthesizer
from app.orchestrator.prompts import classify_out_of_scope, get_out_of_scope_refusal_message
from app.orchestrator.retriever import tool_retriever
from app.tools.base import BaseTool
from app.tools.registry import tool_registry

MAX_STEPS_PER_RUN = 10        # 한 번의 스트림(사용자 요청/재개)에서 도는 최대 LLM 스텝
MAX_STEPS_TOTAL = 40          # Task 전체 누적 상한
RUN_TIME_BUDGET_SECONDS = 150
MAX_TOOL_RESULT_CHARS = 6000
MAX_PROMPT_MESSAGES = 60      # 프롬프트에 넣는 최근 메시지 수
MAX_STORED_MESSAGES = 120
OLD_TOOL_RESULT_CHARS = 800   # 오래된 도구 결과는 줄여서 프롬프트에 넣음
RETRIEVE_TOP_K = 8
MAX_DOMAIN_TOOLS = 16
ALWAYS_AVAILABLE_TOOLS = ["lookup_campus_sites", "campus_web_fetch", "campus_client_browse"]

_STUDENT_ID_RE = re.compile(r"\b(?:19|20)\d{7}\b")


@dataclass
class RunContext:
    """요청마다 새로 받는 실행 컨텍스트 (토큰 포함, 저장하지 않음)."""
    client: str
    client_context: Dict[str, Any]
    exec_context: Dict[str, Any]
    has_action_runner: bool
    is_app: bool
    started_at: float = field(default_factory=time.monotonic)


@dataclass
class CallOutcome:
    """도구 호출 1건의 결과: 결과 텍스트 또는 인터럽트."""
    content: Optional[str] = None
    pending: Optional[PendingInterrupt] = None
    pause_events: List[AgentStreamEvent] = field(default_factory=list)


def _extract_token(ctx: Dict[str, Any]) -> str:
    raw = (
        ctx.get("auth") or ctx.get("authorization") or ctx.get("accessToken")
        or ctx.get("access_token") or ctx.get("token") or ctx.get("jwt") or ""
    )
    return str(raw).replace("Bearer ", "").strip() if raw else ""


def build_run_context(client: str, client_context: Optional[Dict[str, Any]], query: str) -> RunContext:
    ctx = dict(client_context or {})
    is_app = bool(ctx.get("isApp", False))
    has_runner = bool(ctx.get("hasActionRunner") or ctx.get("hasExtension") or is_app)
    token = _extract_token(ctx)
    return RunContext(
        client=client,
        client_context=ctx,
        exec_context={
            "auth": token,
            "authorization": f"Bearer {token}" if token else "",
            "accessToken": token,
            "client": client,
            "query": query,
        },
        has_action_runner=has_runner,
        is_app=is_app,
    )


def _truncate(text: str, limit: int = MAX_TOOL_RESULT_CHARS) -> str:
    return text if len(text) <= limit else text[:limit] + "\n…(이하 생략)"


def _mask(text: str) -> str:
    return _STUDENT_ID_RE.sub("[학번 마스킹]", sanitize_text(text))


def _domain_for_action(action_id: str, category: str) -> str:
    """단말기 액션 결과를 카드/SSV 파서에 넘길 도메인 (기존 엔진 규칙과 동일)."""
    a = action_id.lower()
    if any(k in a for k in ["timetable", "sreg", "tlsn"]):
        return "TIMETABLE"
    if any(k in a for k in ["grade", "mrks"]):
        return "GRADE"
    if any(k in a for k in ["lms", "assign", "course"]):
        return "LMS"
    if any(k in a for k in ["library", "lib", "seat"]):
        return "LIBRARY"
    return (category or "PORTAL").upper()


class AgentRuntime:
    # ------------------------------------------------------------------ #
    # 진입점
    # ------------------------------------------------------------------ #
    async def start(
        self,
        request: ChatRequest,
        task_id: Optional[str] = None,
    ) -> AsyncGenerator[AgentStreamEvent, None]:
        """새 요청 또는 기존 Task에 이어지는 사용자 메시지."""
        task = await agent_task_store.load(task_id) if task_id else None
        rt = build_run_context(request.client, request.client_context, request.message)

        # 범위 밖 질문 차단은 새 작업에만 적용 (되묻기에 대한 짧은 답변이 오탐되지 않도록)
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

        if not await agent_task_store.acquire_lock(task.task_id):
            yield AgentStreamEvent(event_type="ERROR", error="이전 요청을 아직 처리하고 있습니다. 잠시 후 다시 시도해 주세요.")
            yield AgentStreamEvent(event_type="DONE")
            return

        try:
            task.client = request.client
            task.client_context = strip_secrets(rt.client_context)
            task.status = "running"
            yield self._task_event(task)

            if not is_new and task.pending is not None:
                # 대기 중이던 인터럽트를 버튼 대신 채팅 메시지로 해소
                self._resolve_pending_with_message(task, request.message)
            else:
                task.messages.append({"role": "user", "content": request.message})
                task.turn_count += 1

            async for ev in self._run_loop(task, rt):
                yield ev
        except Exception as e:
            logger.error(f"[AGENT_TASK_ERROR] task={task.task_id} {e}", exc_info=True)
            task.status = "failed"
            await agent_task_store.save(task)
            yield AgentStreamEvent(event_type="ERROR", error=str(e), task_id=task.task_id)
            yield AgentStreamEvent(event_type="DONE")
        finally:
            await agent_task_store.release_lock(task.task_id)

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
        task = await agent_task_store.load(task_id)
        if task is None:
            yield AgentStreamEvent(event_type="ERROR", error="작업이 만료되었거나 존재하지 않습니다. 다시 요청해 주세요.")
            yield AgentStreamEvent(event_type="DONE")
            return
        if task.pending is None or task.pending.kind != kind:
            yield AgentStreamEvent(
                event_type="ERROR",
                task_id=task.task_id,
                error=f"이 작업은 지금 '{kind}' 응답을 기다리고 있지 않습니다. (현재 상태: {task.status})",
            )
            yield AgentStreamEvent(event_type="DONE")
            return
        if kind == "client_action" and action_id and task.pending.payload.get("action_id") != action_id:
            yield AgentStreamEvent(event_type="ERROR", task_id=task.task_id, error="대기 중인 단말기 작업과 결과가 일치하지 않습니다.")
            yield AgentStreamEvent(event_type="DONE")
            return

        if not await agent_task_store.acquire_lock(task.task_id):
            yield AgentStreamEvent(event_type="ERROR", task_id=task.task_id, error="이미 처리 중인 응답입니다.")
            yield AgentStreamEvent(event_type="DONE")
            return

        rt = build_run_context(client or task.client, {**task.client_context, **(client_context or {})}, task.latest_user_message())
        try:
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
        except Exception as e:
            logger.error(f"[AGENT_TASK_RESUME_ERROR] task={task.task_id} {e}", exc_info=True)
            task.status = "failed"
            await agent_task_store.save(task)
            yield AgentStreamEvent(event_type="ERROR", error=str(e), task_id=task.task_id)
            yield AgentStreamEvent(event_type="DONE")
        finally:
            await agent_task_store.release_lock(task.task_id)

    # ------------------------------------------------------------------ #
    # 메인 루프
    # ------------------------------------------------------------------ #
    async def _run_loop(self, task: AgentTask, rt: RunContext) -> AsyncGenerator[AgentStreamEvent, None]:
        steps = 0
        while True:
            over_budget = (
                steps >= MAX_STEPS_PER_RUN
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
            tool_schemas = control_tool_schemas() + [t.get_schema() for t in domain_tools]
            messages = [{"role": "system", "content": build_agent_system_prompt(rt.client, rt.has_action_runner)}]
            messages += self._prompt_messages(task)

            response = None
            streamed_content = False
            try:
                async for event_type, data in llm_client.stream_chat_with_tools(
                    messages=messages, tools=tool_schemas, tool_choice="auto", temperature=0.1,
                ):
                    if event_type == "thinking_chunk" and data:
                        yield AgentStreamEvent(event_type="THINKING", thinking=data)
                    elif event_type == "content_chunk" and data:
                        streamed_content = True
                        yield AgentStreamEvent(event_type="TOKEN", content=data)
                    elif event_type == "done":
                        response = data
            except Exception as e:
                logger.warning(f"[AGENT_TASK] streaming step failed: {e}; trying non-streaming")
                try:
                    response = await llm_client.chat_with_tools(
                        messages=messages, tools=tool_schemas, tool_choice="auto", temperature=0.1,
                    )
                except Exception as fb:
                    raise RuntimeError(f"LLM 호출에 실패했습니다: {fb}") from fb

            steps += 1
            task.step_count += 1
            response = response or {}
            content = str(response.get("content") or "")
            tool_calls = self._assign_call_ids(response)

            logger.info(
                f"[AGENT_TASK_STEP] task={task.task_id} step={task.step_count} "
                f"calls={[tc['function']['name'] for tc in tool_calls]}"
            )

            if not tool_calls:
                if content.strip():
                    if not streamed_content:
                        yield AgentStreamEvent(event_type="TOKEN", content=content)
                    task.messages.append({"role": "assistant", "content": content})
                    async for ev in self._complete(task):
                        yield ev
                    return
                async for ev in self._finalize_without_tools(task, rt, note="지금까지 확인한 결과로 사용자에게 최종 답변을 작성하세요."):
                    yield ev
                return

            task.messages.append({
                "role": "assistant",
                "content": content or None,
                "tool_calls": [
                    {
                        "id": tc["id"],
                        "type": "function",
                        "function": {
                            "name": tc["function"]["name"],
                            "arguments": json.dumps(tc["function"].get("arguments") or {}, ensure_ascii=False),
                        },
                    }
                    for tc in tool_calls
                ],
            })

            for idx, tc in enumerate(tool_calls):
                outcome = CallOutcome()
                async for ev in self._handle_call(task, rt, tc, outcome):
                    yield ev
                if outcome.pending is not None:
                    outcome.pending.payload["skipped_call_ids"] = [
                        {"id": later["id"], "name": later["function"]["name"]} for later in tool_calls[idx + 1:]
                    ]
                    async for ev in self._pause(task, outcome):
                        yield ev
                    return
                task.messages.append({
                    "role": "tool",
                    "tool_call_id": tc["id"],
                    "name": tc["function"]["name"],
                    "content": outcome.content or "{}",
                })

            await agent_task_store.save(task)  # 스텝 단위 체크포인트

    # ------------------------------------------------------------------ #
    # 도구 호출 처리
    # ------------------------------------------------------------------ #
    async def _handle_call(
        self, task: AgentTask, rt: RunContext, tc: Dict[str, Any], outcome: CallOutcome,
    ) -> AsyncGenerator[AgentStreamEvent, None]:
        name = tc["function"]["name"]
        args = tc["function"].get("arguments") or {}
        if not isinstance(args, dict):
            args = {"query": str(args)}

        if name == UPDATE_PLAN:
            items = normalize_plan(args.get("items"))
            task.plan = [PlanItemPayload(**it) for it in items]
            yield AgentStreamEvent(event_type="PLAN", task_id=task.task_id, plan=task.plan)
            outcome.content = json.dumps({"ok": True, "items": len(items)}, ensure_ascii=False)
            return

        if name == ASK_USER:
            question = str(args.get("question") or "").strip() or "조금 더 자세히 알려주시겠어요?"
            ask = AskUserPayload(
                question=question,
                options=normalize_options(args.get("options")),
                allow_free_text=args.get("allow_free_text") is not False,
            )
            outcome.pending = PendingInterrupt(
                kind="user_input", tool_call_id=tc["id"], tool_name=name, payload={"ask": ask.model_dump()},
            )
            outcome.pause_events.append(AgentStreamEvent(event_type="ASK_USER", task_id=task.task_id, ask=ask))
            return

        if name == REQUEST_CONFIRMATION:
            bound_name = str(args.get("tool_name") or "")
            bound_args = args.get("tool_arguments") if isinstance(args.get("tool_arguments"), dict) else {}
            bound_tool = tool_registry.get_tool(bound_name) if bound_name else None
            if bound_tool is None or bound_name in CONTROL_TOOL_NAMES:
                outcome.content = json.dumps(
                    {"error": f"승인 후 실행할 도구 '{bound_name}'를 찾을 수 없습니다. 올바른 도구 이름으로 다시 요청하세요."},
                    ensure_ascii=False,
                )
                return
            self._request_confirmation(
                task, outcome, tc["id"], name, bound_tool, bound_args,
                title=str(args.get("title") or bound_tool.name),
                summary=str(args.get("summary") or ""),
                details=args.get("details"),
                direct=False,
            )
            return

        tool = tool_registry.get_tool(name)
        if tool is None:
            outcome.content = json.dumps({"error": f"'{name}' 도구가 없습니다. 제공된 도구 목록에서 고르세요."}, ensure_ascii=False)
            return

        # 변경 작업을 승인 없이 바로 호출하면 런타임이 승인 요청으로 바꾼다 (안전장치)
        if is_mutation_tool(tool) and call_signature(tool.name, args) not in task.approved_signatures:
            rule = getattr(tool, "rule", None)
            self._request_confirmation(
                task, outcome, tc["id"], tool.name, tool, args,
                title=getattr(rule, "title", None) or tool.name,
                summary=getattr(rule, "confirmation_message", None) or "학교 시스템에 변경 사항이 저장됩니다.",
                details=describe_arguments(tool, args),
                direct=True,
            )
            return

        async for ev in self._execute_domain_tool(task, rt, tool, args, tc["id"], outcome):
            yield ev

    def _request_confirmation(
        self,
        task: AgentTask,
        outcome: CallOutcome,
        tool_call_id: str,
        call_name: str,
        bound_tool: BaseTool,
        bound_args: Dict[str, Any],
        *,
        title: str,
        summary: str,
        details: Any,
        direct: bool,
    ) -> None:
        detail_items = []
        if isinstance(details, list):
            for d in details[:10]:
                if isinstance(d, dict) and d.get("label"):
                    detail_items.append(ConfirmationDetail(label=str(d["label"]), value=str(d.get("value") or "")))
        confirmation = ConfirmationPayload(
            confirmation_id=f"cfm_{uuid4().hex[:12]}",
            title=title[:60],
            summary=summary[:300] or "이 작업을 실행할까요?",
            details=detail_items,
        )
        outcome.pending = PendingInterrupt(
            kind="confirmation",
            tool_call_id=tool_call_id,
            tool_name=call_name,
            payload={
                "confirmation": confirmation.model_dump(),
                "bound_tool": bound_tool.name,
                "bound_args": bound_args,
                "direct": direct,  # True면 대기 중인 tool_call 자체가 변경 작업
            },
        )
        outcome.pause_events.append(
            AgentStreamEvent(event_type="CONFIRM_REQUIRED", task_id=task.task_id, confirmation=confirmation)
        )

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
        # 지연 import: 엔진 모듈이 크고 이 모듈을 역으로 참조하지 않도록
        from app.orchestrator.engine import orchestrator

        if tool.name not in task.pinned_tools:
            task.pinned_tools.append(tool.name)

        request = ChatRequest(
            message=task.latest_user_message() or "",
            client=rt.client if rt.client in ("INTIP", "UNIDORM", "WEB") else "WEB",
            session_id=task.task_id,
            client_context=rt.client_context,
        )
        summary_parts: List[str] = []
        raw_last: Any = None
        dispatched = None

        async for res in orchestrator._execute_tool(
            tool=tool,
            tool_args=args,
            request=request,
            exec_context=rt.exec_context,
            emitted_cards=set(),
            emitted_actions=set(),
            academic_context={},
        ):
            event, summary = res[0], res[1]
            raw = res[4] if len(res) > 4 else None
            if event is not None:
                if event.event_type == "ACTION_REQUIRED" and event.action is not None:
                    event.action.session_id = task.task_id
                    if approved:
                        event.action.user_confirmed = True
                    dispatched = event.action
                yield event
            if summary:
                summary_parts.append(summary)
            if raw is not None:
                raw_last = raw

        if dispatched is not None:
            is_browse = dispatched.protocol == "BROWSER_SNAPSHOT"
            outcome.pending = PendingInterrupt(
                kind="client_action",
                tool_call_id=tool_call_id,
                tool_name=tool.name,
                payload={
                    "action_id": dispatched.action_id,
                    "category": tool.category,
                    "is_browse": is_browse,
                    "url": dispatched.request.url if is_browse else None,
                },
            )
            return

        text = "".join(summary_parts).strip()
        if not text and raw_last is not None:
            try:
                text = json.dumps(raw_last, ensure_ascii=False, default=str)
            except Exception:
                text = str(raw_last)
        outcome.content = _truncate(_mask(text)) if text else json.dumps({"status": "success", "data": None}, ensure_ascii=False)

    # ------------------------------------------------------------------ #
    # 인터럽트: 일시정지 / 해소
    # ------------------------------------------------------------------ #
    async def _pause(self, task: AgentTask, outcome: CallOutcome) -> AsyncGenerator[AgentStreamEvent, None]:
        task.pending = outcome.pending
        task.status = AWAITING_STATUS_BY_KIND[outcome.pending.kind]
        await agent_task_store.save(task)
        for ev in outcome.pause_events:
            yield ev
        logger.info(f"[AGENT_TASK_PAUSED] task={task.task_id} status={task.status} tool={outcome.pending.tool_name}")
        yield self._task_event(task)
        yield AgentStreamEvent(event_type="DONE")

    def _close_pending(self, task: AgentTask, content: str) -> None:
        """대기 중이던 tool_call에 결과를 붙이고, 같은 턴에서 밀려난 호출들도 마무리한다."""
        pending = task.pending
        if pending is None:
            return
        task.messages.append({
            "role": "tool",
            "tool_call_id": pending.tool_call_id,
            "name": pending.tool_name,
            "content": content,
        })
        for skipped in pending.payload.get("skipped_call_ids") or []:
            task.messages.append({
                "role": "tool",
                "tool_call_id": skipped["id"],
                "name": skipped["name"],
                "content": json.dumps(
                    {"skipped": True, "reason": "앞선 단계에서 사용자 응답을 기다리느라 실행하지 않았습니다. 필요하면 다시 호출하세요."},
                    ensure_ascii=False,
                ),
            })
        task.pending = None

    def _resolve_pending_with_message(self, task: AgentTask, message: str) -> None:
        """대기 중에 사용자가 버튼 대신 채팅으로 답한 경우."""
        kind = task.pending.kind if task.pending else None
        if kind == "user_input":
            self._close_pending(task, json.dumps({"answer": message.strip()}, ensure_ascii=False))
        elif kind == "confirmation":
            self._close_pending(task, json.dumps(
                {"approved": False, "user_message": message.strip(),
                 "note": "사용자가 승인 버튼 대신 메시지를 보냈습니다. 실행하지 않았습니다. 메시지 내용에 맞게 진행하세요."},
                ensure_ascii=False,
            ))
        elif kind == "client_action":
            self._close_pending(task, json.dumps(
                {"success": False, "note": "단말기 작업 결과를 받기 전에 사용자가 새 메시지를 보냈습니다."},
                ensure_ascii=False,
            ))
            task.messages.append({"role": "user", "content": message})
            task.turn_count += 1

    async def _apply_confirmation(
        self, task: AgentTask, rt: RunContext, approved: bool,
    ) -> AsyncGenerator[AgentStreamEvent, None]:
        pending = task.pending
        bound_name = pending.payload.get("bound_tool")
        bound_args = pending.payload.get("bound_args") or {}
        direct = bool(pending.payload.get("direct"))
        bound_tool = tool_registry.get_tool(bound_name) if bound_name else None

        if not approved or bound_tool is None:
            self._close_pending(task, json.dumps(
                {"approved": False, "note": "사용자가 실행을 취소했습니다. 실행하지 말고, 바꿀 내용이 있는지 물어보세요."},
                ensure_ascii=False,
            ))
            return

        task.approved_signatures.append(call_signature(bound_tool.name, bound_args))
        if direct:
            # 대기 중인 tool_call 자체가 변경 작업 → 그 id로 바로 실행
            tool_call_id = pending.tool_call_id
            skipped = pending.payload.get("skipped_call_ids") or []
            task.pending = None
        else:
            self._close_pending(task, json.dumps({"approved": True, "note": "사용자가 승인했습니다. 승인된 작업을 실행합니다."}, ensure_ascii=False))
            tool_call_id = f"call_{uuid4().hex[:12]}"
            skipped = []
            task.messages.append({
                "role": "assistant",
                "content": None,
                "tool_calls": [{
                    "id": tool_call_id,
                    "type": "function",
                    "function": {"name": bound_tool.name, "arguments": json.dumps(bound_args, ensure_ascii=False)},
                }],
            })

        outcome = CallOutcome()
        async for ev in self._execute_domain_tool(task, rt, bound_tool, bound_args, tool_call_id, outcome, approved=True):
            yield ev
        if outcome.pending is not None:
            outcome.pending.payload["skipped_call_ids"] = skipped
            async for ev in self._pause(task, outcome):
                yield ev
            return
        task.messages.append({"role": "tool", "tool_call_id": tool_call_id, "name": bound_tool.name, "content": outcome.content or "{}"})
        for s in skipped:
            task.messages.append({"role": "tool", "tool_call_id": s["id"], "name": s["name"],
                                  "content": json.dumps({"skipped": True}, ensure_ascii=False)})

    def _apply_action_result(
        self,
        task: AgentTask,
        rt: RunContext,
        success: Optional[bool],
        data: Any,
        error_code: Optional[str],
        error_message: Optional[str],
    ) -> List[AgentStreamEvent]:
        from app.orchestrator.engine import AgentOrchestrator

        pending = task.pending
        payload = pending.payload
        action_id = str(payload.get("action_id") or "")
        is_browse = bool(payload.get("is_browse"))
        domain = "CAMPUS_BROWSE" if is_browse else _domain_for_action(action_id, payload.get("category") or "")
        query = task.latest_user_message()
        events: List[AgentStreamEvent] = []

        if not success:
            code = str(error_code or "").upper()
            result: Dict[str, Any] = {"success": False, "error_code": code or None, "error_message": error_message}
            if code in ("AUTH_REQUIRED", "NO_CREDENTIALS"):
                result["hint"] = "사용자 포털 계정 연동이 필요합니다. 연동 후 다시 요청하도록 짧게 안내하세요."
                card = CardSynthesizer.synthesize_for_domain(domain="PORTAL", data="AUTH_REQUIRED", query=query, is_app=rt.is_app)
                if card:
                    events.append(AgentStreamEvent(event_type="CARD", card=card))
            elif code == "USER_CANCELLED":
                result["hint"] = "사용자가 단말기에서 실행을 취소했습니다. 실행되지 않았습니다."
            self._close_pending(task, json.dumps(result, ensure_ascii=False))
            return events

        if is_browse:
            content = AgentOrchestrator._format_browse_snapshot(data if data is not None else {})
        else:
            normalized, parse_error = normalize_action_callback_data(domain, data or {})
            if parse_error:
                content = json.dumps({"success": False, "error_message": parse_error}, ensure_ascii=False)
            else:
                try:
                    card = CardSynthesizer.synthesize_for_domain(
                        domain=domain, tool_name=pending.tool_name, data=normalized, query=query, is_app=rt.is_app,
                    )
                    if card:
                        events.append(AgentStreamEvent(event_type="CARD", card=card))
                except Exception as e:
                    logger.warning(f"[AGENT_TASK] card synthesis failed for {domain}: {e}")
                content = _truncate(_mask(json.dumps({"success": True, "data": normalized}, ensure_ascii=False, default=str)))

        self._close_pending(task, content)
        return events

    # ------------------------------------------------------------------ #
    # 마무리
    # ------------------------------------------------------------------ #
    async def _finalize_without_tools(self, task: AgentTask, rt: RunContext, note: str) -> AsyncGenerator[AgentStreamEvent, None]:
        messages = [{"role": "system", "content": build_agent_system_prompt(rt.client, rt.has_action_runner)}]
        messages += self._prompt_messages(task)
        messages.append({"role": "system", "content": note})
        chunks: List[str] = []
        async for token in llm_client.stream_chat(messages=messages):
            chunks.append(token)
            yield AgentStreamEvent(event_type="TOKEN", content=token)
        text = "".join(chunks).strip()
        if not text:
            text = "확인한 정보로 답변을 만들지 못했습니다. 질문을 조금 바꿔서 다시 말씀해 주세요."
            yield AgentStreamEvent(event_type="TOKEN", content=text)
        task.messages.append({"role": "assistant", "content": text})
        async for ev in self._complete(task):
            yield ev

    async def _complete(self, task: AgentTask) -> AsyncGenerator[AgentStreamEvent, None]:
        task.status = "completed"
        task.pending = None
        if len(task.messages) > MAX_STORED_MESSAGES:
            task.messages = self._trim_to_user_boundary(task.messages[-MAX_STORED_MESSAGES:])
        await agent_task_store.save(task)
        yield self._task_event(task)
        yield AgentStreamEvent(event_type="DONE")

    # ------------------------------------------------------------------ #
    # 보조
    # ------------------------------------------------------------------ #
    async def _select_tools(self, task: AgentTask, rt: RunContext) -> List[BaseTool]:
        if not tool_registry.list_tools():
            await tool_registry.initialize_all_tools()
        if not tool_retriever.is_indexed:
            await tool_retriever.index_tools(tool_registry.list_tools())

        query = self._retrieval_query(task)
        selected: List[BaseTool] = []
        seen = set()

        def add(t: Optional[BaseTool]) -> None:
            if t is not None and t.name not in seen and t.name not in CONTROL_TOOL_NAMES:
                seen.add(t.name)
                selected.append(t)

        for name in task.pinned_tools:
            add(tool_registry.get_tool(name))
        try:
            for t in await tool_retriever.retrieve(query=query, history=None, top_k=RETRIEVE_TOP_K):
                add(t)
        except Exception as e:
            logger.warning(f"[AGENT_TASK] tool retrieval failed: {e}")
        for name in ALWAYS_AVAILABLE_TOOLS:
            add(tool_registry.get_tool(name))
        return selected[:MAX_DOMAIN_TOOLS]

    @staticmethod
    def _retrieval_query(task: AgentTask) -> str:
        """최근 사용자 발화 + ask_user 답변을 합쳐 도구 검색어로 쓴다."""
        parts: List[str] = []
        for msg in reversed(task.messages):
            if msg.get("role") == "user":
                parts.append(str(msg.get("content") or ""))
                break
            if msg.get("role") == "tool" and msg.get("name") == ASK_USER:
                try:
                    parts.append(str(json.loads(msg.get("content") or "{}").get("answer") or ""))
                except Exception:
                    pass
        return " ".join(reversed([p for p in parts if p])) or "인천대학교"

    @staticmethod
    def _assign_call_ids(response: Dict[str, Any]) -> List[Dict[str, Any]]:
        """모델/폴백 파서가 준 id는 턴마다 겹칠 수 있어 항상 새 id를 붙인다."""
        calls = []
        for tc in response.get("tool_calls") or []:
            fn = tc.get("function") or {}
            name = str(fn.get("name") or "").strip()
            if not name:
                continue
            args = fn.get("arguments")
            if isinstance(args, str):
                try:
                    args = json.loads(args) if args.strip() else {}
                except Exception:
                    args = {"query": args}
            calls.append({
                "id": f"call_{uuid4().hex[:12]}",
                "type": "function",
                "function": {"name": name, "arguments": args if isinstance(args, dict) else {}},
            })
        return calls

    @staticmethod
    def _trim_to_user_boundary(messages: List[Dict[str, Any]]) -> List[Dict[str, Any]]:
        """잘린 앞부분이 tool/assistant(tool_calls)로 시작하지 않도록 첫 user 메시지부터 남긴다."""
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
    def _task_event(task: AgentTask) -> AgentStreamEvent:
        return AgentStreamEvent(
            event_type="TASK",
            task_id=task.task_id,
            task_status=task.status,
            plan=task.plan or None,
        )


agent_runtime = AgentRuntime()
