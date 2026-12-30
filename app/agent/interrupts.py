"""
에이전트 인터럽트 일시정지, 대기 해제 및 승인 적용 핸들러
"""
import json
import re
from typing import Any, AsyncGenerator, Callable, Dict, List
from uuid import uuid4

from app.agent.browser.controller import BROWSER_TOOL_NAMES
from app.agent.control_tools import call_signature
from app.agent.policy import record_rejection
from app.agent.state import AWAITING_STATUS_BY_KIND, AgentTask
from app.agent.store import agent_task_store
from app.agent.turn_context import CallOutcome, RunContext, _grant_intent_credit, _user_turn
from app.core.logging import logger
from app.llm.schemas import AgentStreamEvent
from app.tools.registry import tool_registry


def append_skipped_calls(task: AgentTask, skipped_calls: List[Dict[str, Any]]) -> None:
    reason = "앞선 단계에서 사용자 응답을 기다리느라 실행하지 않았습니다. 필요하면 다시 호출하세요."
    for skipped in skipped_calls:
        task.messages.append({
            "role": "tool",
            "tool_call_id": skipped["id"],
            "name": skipped["name"],
            "content": json.dumps({"skipped": True, "reason": reason}, ensure_ascii=False),
        })


def append_after_calls(task: AgentTask, payload: Dict[str, Any]) -> None:
    after_calls = payload.get("after_calls")
    if isinstance(after_calls, list):
        reason = "앞선 단계에서 사용자 응답을 기다리느라 실행하지 않았습니다. 필요하면 다시 호출하세요."
        for item in after_calls:
            if not isinstance(item, dict) or not item.get("id"):
                continue
            if item.get("completed"):
                task.messages.append({
                    "role": "tool",
                    "tool_call_id": item["id"],
                    "name": item.get("name") or "",
                    "content": str(item.get("content") or "{}"),
                })
            else:
                task.messages.append({
                    "role": "tool",
                    "tool_call_id": item["id"],
                    "name": item.get("name") or "",
                    "content": json.dumps({"skipped": True, "reason": reason}, ensure_ascii=False),
                })
        return
    append_skipped_calls(task, payload.get("skipped_call_ids") or [])


def close_pending(task: AgentTask, content: str) -> None:
    pending = task.pending
    if pending is None:
        return
    task.messages.append({
        "role": "tool",
        "tool_call_id": pending.tool_call_id,
        "name": pending.tool_name,
        "content": content,
    })
    append_after_calls(task, pending.payload or {})
    task.pending = None


_OFF_TOPIC_QUESTION_RE = re.compile(
    r"\?$|뭐야|뭐지|언제|어디|알려\s*줘|알려\s*줄래|어때|몇\s*시|어떻게",
)


def is_off_topic_question(message: str) -> bool:
    """슬롯 필링(user_input) 대기 중 사용자가 딴 질문을 했는지 가볍게 판별한다."""
    text = (message or "").strip()
    if len(text) < 2:
        return False
    return bool(_OFF_TOPIC_QUESTION_RE.search(text))


def resolve_pending_with_message(task: AgentTask, message: str) -> None:
    kind = task.pending.kind if task.pending else None
    if kind == "user_input":
        cleaned = message.strip()
        if is_off_topic_question(cleaned):
            pending_question = str((task.pending.payload or {}).get("question") or "") if task.pending else ""
            close_pending(
                task,
                json.dumps(
                    {
                        "answer": cleaned,
                        "interrupted_question": True,
                        "previous_ask_question": pending_question,
                        "note": "사용자가 직전 질문에 답하는 대신 별도의 질문을 했습니다. 먼저 이 질문에 답한 뒤, 원래 확인하려던 질문으로 자연스럽게 이어가세요.",
                    },
                    ensure_ascii=False,
                ),
            )
            return
        close_pending(task, json.dumps({"answer": cleaned}, ensure_ascii=False))
    elif kind == "confirmation":
        close_pending(
            task,
            json.dumps(
                {
                    "approved": False,
                    "user_message": message.strip(),
                    "note": "사용자가 승인 버튼 대신 메시지를 보냈습니다. 실행하지 않았습니다. 메시지 내용에 맞게 진행하세요.",
                },
                ensure_ascii=False,
            ),
        )
    elif kind == "client_action":
        close_pending(
            task,
            json.dumps({"success": False, "note": "단말기 작업 결과를 받기 전에 사용자가 새 메시지를 보냈습니다."}, ensure_ascii=False),
        )
        task.messages.append({"role": "user", "content": message})
        task.turn_count += 1


async def pause_task(
    task: AgentTask,
    outcome: CallOutcome,
    *,
    task_event_fn: Callable[[AgentTask], AgentStreamEvent],
) -> AsyncGenerator[AgentStreamEvent, None]:
    task.pending = outcome.pending
    task.status = AWAITING_STATUS_BY_KIND[outcome.pending.kind]
    await agent_task_store.save(task)
    for ev in outcome.pause_events:
        yield ev
    logger.info(f"[AGENT_TASK_PAUSED] task={task.task_id} status={task.status} tool={outcome.pending.tool_name}")
    yield task_event_fn(task)
    yield AgentStreamEvent(event_type="DONE")


async def apply_confirmation(
    task: AgentTask,
    rt: RunContext,
    approved: bool,
    *,
    execute_browser_fn: Callable[..., AsyncGenerator[AgentStreamEvent, None]],
    execute_domain_fn: Callable[..., AsyncGenerator[AgentStreamEvent, None]],
    pause_fn: Callable[..., AsyncGenerator[AgentStreamEvent, None]],
) -> AsyncGenerator[AgentStreamEvent, None]:
    pending = task.pending
    bound_name = pending.payload.get("bound_tool")
    bound_args = pending.payload.get("bound_args") or {}
    direct = bool(pending.payload.get("direct"))
    is_browser = bound_name in BROWSER_TOOL_NAMES
    bound_tool = None if is_browser else (tool_registry.get_tool(bound_name) if bound_name else None)

    if not approved or (bound_tool is None and not is_browser):
        task.declined_turn = _user_turn(task)
        record_rejection(task, _user_turn(task), bound_name or "", bound_args)
        close_pending(
            task,
            json.dumps(
                {"approved": False, "note": "사용자가 실행을 취소했습니다. 승인 카드를 다시 띄우지 말고, 실행하지 않았음을 알린 뒤 바꿀 내용이 있는지 물어보세요."},
                ensure_ascii=False,
            ),
        )
        return

    task.approved_signatures.append(call_signature(bound_name, bound_args))
    if is_browser and not direct:
        _grant_intent_credit(task)
    if direct:
        tool_call_id = pending.tool_call_id
        skipped = pending.payload.get("skipped_call_ids") or []
        task.pending = None
    else:
        close_pending(task, json.dumps({"approved": True, "note": "사용자가 승인했습니다. 승인된 작업을 실행합니다."}, ensure_ascii=False))
        tool_call_id = f"call_{uuid4().hex[:12]}"
        skipped = []
        task.messages.append({
            "role": "assistant",
            "content": None,
            "tool_calls": [{
                "id": tool_call_id,
                "type": "function",
                "function": {"name": bound_name, "arguments": json.dumps(bound_args, ensure_ascii=False)},
            }],
        })

    outcome = CallOutcome()
    if is_browser:
        async for ev in execute_browser_fn(task, rt, bound_name, bound_args, tool_call_id, outcome, approved=True):
            yield ev
    else:
        async for ev in execute_domain_fn(task, rt, bound_tool, bound_args, tool_call_id, outcome, approved=True):
            yield ev

    if outcome.pending is not None:
        outcome.pending.payload["skipped_call_ids"] = skipped
        async for ev in pause_fn(task, outcome):
            yield ev
        return
    # 승인 서명은 1회 실행 완료 즉시 소비해 동일 태스크 내 승인 재사용을 차단한다.
    executed_sig = call_signature(bound_name, bound_args)
    if executed_sig in task.approved_signatures:
        task.approved_signatures.remove(executed_sig)
    task.messages.append({"role": "tool", "tool_call_id": tool_call_id, "name": bound_name, "content": outcome.content or "{}"})
    if outcome.content and '"auth_required": true' not in outcome.content.lower() and '"persisted": false' not in outcome.content.lower():
        task.approved_mutations_turn = _user_turn(task)
    append_skipped_calls(task, skipped)
