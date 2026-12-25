"""
에이전트 변경(MUTATION) 및 예약 작업 승인 요청/사전 게이트 헬퍼
"""
import json
from typing import Any, Dict, List, Optional
from uuid import uuid4

from app.agent.control_tools import CONTROL_TOOL_NAMES
from app.agent.episodes import turn_messages
from app.agent.jobs.recipe import RecipeError, build_recipe, describe_condition, describe_steps, successful_calls
from app.agent.jobs.runner import item_keys, parse_tool_items
from app.agent.policy import check_rejection_guard, has_required_auth, missing_intip_auth_result, tool_auth_kind
from app.agent.state import AgentTask, PendingInterrupt
from app.agent.turn_context import CallOutcome, RunContext, _browser_target, _user_turn
from app.core.logging import logger
from app.llm.schemas import AgentStreamEvent, ConfirmationDetail, ConfirmationPayload
from app.orchestrator.card_synthesizer import CardSynthesizer
from app.tools.agent_job_tool import ALERT_TOOL_NOTES, alert_tool_for_recipe
from app.tools.base import BaseTool


def job_seen_keys(turn: List[Dict[str, Any]], key: str) -> List[str]:
    for m in reversed(turn):
        if m.get("role") != "tool" or m.get("name") in CONTROL_TOOL_NAMES:
            continue
        items = parse_tool_items(str(m.get("content") or ""))
        if items is not None:
            return item_keys(items, key)[:200]
    return []


def job_preview(turn: List[Dict[str, Any]]) -> str:
    """승인 카드용: 이번 턴 마지막 조회 결과의 항목 제목 몇 개."""
    for m in reversed(turn):
        if m.get("role") != "tool" or m.get("name") in CONTROL_TOOL_NAMES:
            continue
        items = parse_tool_items(str(m.get("content") or ""))
        if items is None:
            continue
        titles = [str(it.get("title") or "").strip() for it in items if it.get("title")][:3]
        if not titles:
            return "지금은 해당 항목이 없어요"
        more = f" 외 {len(items) - len(titles)}건" if len(items) > len(titles) else ""
        return " / ".join(t[:40] for t in titles) + more
    return ""


def build_intip_auth_required_events(
    task: AgentTask,
    rt: RunContext,
    tool_name: str,
    outcome: CallOutcome,
) -> List[AgentStreamEvent]:
    """인팁 토큰이 없을 때 인증 유도 카드를 생성하고 outcome.content를 채운다."""
    res = missing_intip_auth_result(rt.is_app)
    card = CardSynthesizer.synthesize_for_domain(
        domain="INTIP", tool_name=tool_name, data=res, query=task.latest_user_message(), is_app=rt.is_app,
    )
    outcome.content = json.dumps(res, ensure_ascii=False)
    return [AgentStreamEvent(event_type="CARD", card=card)] if card else []


def preflight_mutation_gate(
    task: AgentTask,
    rt: RunContext,
    tool_name: str,
    args: Dict[str, Any],
    tool: Optional[BaseTool],
    outcome: CallOutcome,
) -> Optional[List[AgentStreamEvent]]:
    """승인 카드를 띄우기 전에 인증 상태와 거절 원장을 검사한다."""
    if tool_auth_kind(tool_name, tool) == "intip" and not has_required_auth(tool_name, tool, rt.exec_context):
        return build_intip_auth_required_events(task, rt, tool_name, outcome)

    blocked_reason = check_rejection_guard(task, _user_turn(task), tool_name, args)
    if blocked_reason:
        logger.info(f"[AGENT_TASK] rejection guard blocked {tool_name} in task={task.task_id}")
        outcome.content = json.dumps({"rejected_previously": True, "error": blocked_reason}, ensure_ascii=False)
        return []
    return None


def attach_confirmation_interrupt(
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
        browser_target=_browser_target(task, bound_name, bound_args),
    )
    outcome.pending = PendingInterrupt(
        kind="confirmation",
        tool_call_id=tool_call_id,
        tool_name=call_name,
        payload={
            "confirmation": confirmation.model_dump(),
            "bound_tool": bound_name,
            "bound_args": bound_args,
            "direct": direct,
        },
    )
    outcome.pause_events.append(
        AgentStreamEvent(event_type="CONFIRM_REQUIRED", task_id=task.task_id, confirmation=confirmation)
    )


def build_job_confirmation(
    task: AgentTask,
    outcome: CallOutcome,
    tool_call_id: str,
    tool: BaseTool,
    args: Dict[str, Any],
    *,
    has_intip_token: bool = True,
) -> None:
    """이번 턴의 공개 조회로 예약 작업 레시피를 만들고 승인 카드를 구성한다."""
    turn = turn_messages(task)
    steps = successful_calls(turn)
    if not steps:
        outcome.content = json.dumps({
            "error": "예약할 확인 방법이 없습니다.",
            "note": "먼저 search_notices 같은 공개 조회 도구로 지금 한 번 확인해 결과를 보여 준 뒤 다시 부르세요. "
                    "포털·개인 기록 확인은 아직 예약할 수 없다고 안내하세요.",
        }, ensure_ascii=False)
        return
    try:
        recipe = build_recipe(
            str(args.get("goal") or task.latest_user_message() or ""),
            steps,
            str(args.get("condition") or "new_items"),
            str(args.get("conditionQuestion") or ""),
        )
    except RecipeError as e:
        outcome.content = json.dumps({"error": f"예약 작업을 만들 수 없습니다: {e}"}, ensure_ascii=False)
        return

    alert_tool = alert_tool_for_recipe(recipe) if has_intip_token else None
    if alert_tool:
        kws = next((st.args.get("keywords") for st in recipe.steps if st.args.get("keywords")), None) or []
        note = ALERT_TOOL_NOTES[alert_tool]
        if alert_tool == "action_notice_keyword" and kws:
            note += f" 키워드 예: {', '.join(map(str, kws[:3]))}"
        outcome.content = json.dumps({
            "error": f"이 요청은 예약 작업이 아니라 {alert_tool}로 처리하세요.", "note": note,
        }, ensure_ascii=False)
        return

    bound = {k: v for k, v in args.items() if k != "recipe"}
    bound["recipe"] = recipe.model_dump()
    bound["seen_keys"] = job_seen_keys(turn, recipe.condition.key)

    raw_repeat = str(args.get("repeatType") or "EVERYDAY").upper()
    if raw_repeat not in ("EVERYDAY", "WEEKDAYS"):
        outcome.content = json.dumps({
            "error": f"예약 작업의 반복 주기 '{raw_repeat}'는 지원되지 않습니다.",
            "note": "예약 작업은 '매일(EVERYDAY)'과 '평일(WEEKDAYS)'만 지원합니다. 특정 요일(예: 매주 월요일)이나 1회성 예약은 지원되지 않음을 솔직히 안내하고, 매일 또는 평일로 대신 설정할지 물어보세요.",
        }, ensure_ascii=False)
        return

    repeat = "평일" if raw_repeat == "WEEKDAYS" else "매일"
    preview = job_preview(turn)
    details = [
        {"label": "일정", "value": f"{repeat} {args.get('targetTime') or ''}".strip()},
        {"label": "확인할 것", "value": describe_steps(recipe)},
        {"label": "알림 조건", "value": describe_condition(recipe.condition)},
    ]
    if preview:
        details.append({"label": "지금 결과", "value": preview})
    attach_confirmation_interrupt(
        task, outcome, tool_call_id, tool.name, tool.name, bound,
        title="예약 작업 만들기",
        summary=f"{recipe.goal} — 정해진 시각마다 서버가 확인하고 조건이 맞을 때만 알려 드려요.",
        details=details,
        direct=True,
    )
