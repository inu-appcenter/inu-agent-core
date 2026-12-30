"""
에이전트 변경(MUTATION) 및 예약 작업 승인 요청/사전 게이트 헬퍼
"""
import json
import re
from typing import Any, Dict, List, Optional
from uuid import uuid4

from app.agent.control_tools import CONTROL_TOOL_NAMES
from app.agent.dates import WEEKDAYS
from app.agent.episodes import turn_messages
from app.agent.jobs.recipe import (
    Recipe,
    RecipeCondition,
    RecipeError,
    RecipeStep,
    build_recipe,
    describe_condition,
    describe_steps,
    is_device_action_safe,
    is_fast_seat_watch_recipe,
    successful_calls,
    validate_recipe,
)
from app.agent.jobs.runner import item_keys, parse_tool_items
from app.agent.policy import check_rejection_guard, has_required_auth, missing_agent_auth_result, tool_auth_kind
from app.agent.state import AgentTask, PendingInterrupt
from app.agent.turn_context import CallOutcome, RunContext, _browser_target, _user_turn
from app.core.logging import logger
from app.llm.schemas import AgentStreamEvent, ConfirmationDetail, ConfirmationPayload
from app.orchestrator.card_synthesizer import CardSynthesizer
from app.tools.base import BaseTool

_HHMM_RE = re.compile(r"^([01]?\d|2[0-3]):([0-5]\d)$")
_CONTINUOUS_WATCH_RE = re.compile(r"계속|매번|반복해서|여러\s*번")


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


def build_agent_auth_required_events(
    task: AgentTask,
    rt: RunContext,
    tool_name: str,
    outcome: CallOutcome,
) -> List[AgentStreamEvent]:
    """자체 에이전트 로그인 세션이 없을 때 포털 연동 유도 카드를 생성하고 outcome.content를 채운다."""
    res = missing_agent_auth_result(rt.is_app)
    card = CardSynthesizer.synthesize_for_domain(
        domain="PORTAL", tool_name=tool_name, data="AUTH_REQUIRED", query=task.latest_user_message(), is_app=rt.is_app,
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
    if tool_auth_kind(tool_name, tool) == "agent" and not has_required_auth(tool_name, tool, rt.exec_context):
        return build_agent_auth_required_events(task, rt, tool_name, outcome)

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
) -> None:
    """이번 턴의 공개 조회 또는 단말기(DEVICE) 액션으로 예약·감시 작업 승인 카드를 구성한다."""
    turn = turn_messages(task)
    execution_side = str(args.get("executionSide") or "SERVER").strip().upper()
    goal = str(args.get("goal") or task.latest_user_message() or "").strip()

    if execution_side == "DEVICE":
        device_action_id = str(args.get("deviceActionId") or "").strip().upper()
        if not is_device_action_safe(device_action_id):
            outcome.content = json.dumps({
                "error": f"지원하지 않거나 변경 작업(MUTATION)인 기기 감시 도구입니다: {device_action_id or '미지정'}",
            }, ensure_ascii=False)
            return
        cond_type = str(args.get("condition") or ("count_increase" if "GRADE" in device_action_id else "new_items")).strip()
        if cond_type not in ("always", "new_items", "nonempty", "llm_check", "count_increase"):
            cond_type = "new_items"
        try:
            recipe = validate_recipe(
                Recipe(
                    execution_side="DEVICE",
                    goal=goal or f"{device_action_id} 감시",
                    steps=[RecipeStep(tool=device_action_id, args={})],
                    condition=RecipeCondition(type=cond_type, question=str(args.get("conditionQuestion") or "")[:200]),
                    fallback="none",
                ).model_dump()
            )
        except RecipeError as e:
            outcome.content = json.dumps({"error": f"예약 작업을 만들 수 없습니다: {e}"}, ensure_ascii=False)
            return
        seen_keys: List[str] = []
    else:
        steps = successful_calls(turn)
        if not steps:
            outcome.content = json.dumps({
                "error": "예약할 확인 방법이 없습니다.",
                "note": "먼저 search_notices, library_reading_rooms_status 같은 공개 조회 도구로 지금 한 번 확인해 결과를 보여 준 뒤 다시 부르세요. "
                        "포털·LMS 개인 기록 감시는 executionSide='DEVICE'와 deviceActionId를 지정하세요.",
            }, ensure_ascii=False)
            return
        try:
            recipe = build_recipe(
                goal,
                steps,
                str(args.get("condition") or "new_items"),
                str(args.get("conditionQuestion") or ""),
            )
        except RecipeError as e:
            outcome.content = json.dumps({"error": f"예약 작업을 만들 수 없습니다: {e}"}, ensure_ascii=False)
            return
        seen_keys = job_seen_keys(turn, recipe.condition.key)

    fast_seat_watch = is_fast_seat_watch_recipe(recipe)
    bound = {k: v for k, v in args.items() if k != "recipe"}
    bound["recipe"] = recipe.model_dump()
    bound["seen_keys"] = seen_keys
    if fast_seat_watch:
        if not args.get("repeatType"):
            bound["repeatType"] = "INTERVAL"
        bound.setdefault("intervalMinutes", 1)
        bound.setdefault("ttlDays", 1)
        if not _CONTINUOUS_WATCH_RE.search(goal):
            bound["oneShot"] = True

    from app.tools.agent_job_tool import resolve_default_repeat

    default_repeat = resolve_default_repeat(execution_side, fast_seat_watch, str(bound.get("targetTime") or ""))
    raw_repeat = str(bound.get("repeatType") or default_repeat).upper()
    if raw_repeat not in ("EVERYDAY", "WEEKDAYS", "WEEKLY", "INTERVAL", "ONCE"):
        outcome.content = json.dumps({
            "error": f"예약 작업의 반복 주기 '{raw_repeat}'는 지원되지 않습니다.",
            "note": "지원하는 반복 주기는 EVERYDAY, WEEKDAYS, WEEKLY, INTERVAL, ONCE입니다.",
        }, ensure_ascii=False)
        return
    bound["repeatType"] = raw_repeat

    raw_time = str(bound.get("targetTime") or "").strip()
    if raw_repeat != "INTERVAL":
        m = _HHMM_RE.match(raw_time)
        if not m:
            outcome.content = json.dumps({"error": "실행 시각(targetTime)을 HH:mm 형식으로 지정해 주세요."}, ensure_ascii=False)
            return
        formatted_time = f"{int(m.group(1)):02d}:{m.group(2)}"
        bound["targetTime"] = formatted_time
    else:
        formatted_time = raw_time

    if raw_repeat == "WEEKLY":
        raw_days = bound.get("weekdays")
        days = sorted({int(d) for d in (raw_days or []) if isinstance(d, (int, str)) and str(d).isdigit() and 0 <= int(d) <= 6})
        if not days:
            outcome.content = json.dumps({"error": "WEEKLY 반복은 weekdays(0=월..6=일) 목록이 필요합니다."}, ensure_ascii=False)
            return
        bound["weekdays"] = days
        day_label = ", ".join(WEEKDAYS[d] for d in days)
        schedule_label = f"매주 {day_label} {formatted_time}".strip()
    elif raw_repeat == "INTERVAL":
        raw_iv = bound.get("intervalMinutes")
        try:
            iv = int(raw_iv) if raw_iv is not None else (1 if fast_seat_watch else 60)
        except (TypeError, ValueError):
            iv = 1 if fast_seat_watch else 60
        min_iv = 1 if fast_seat_watch else (30 if execution_side == "DEVICE" else 15)
        if iv < min_iv:
            iv = min_iv
        iv = min(1440, iv)
        bound["intervalMinutes"] = iv
        schedule_label = f"{iv}분마다 확인"
        if bound.get("oneShot"):
            schedule_label += " (1회 알림 후 자동 종료)"
    elif raw_repeat == "WEEKDAYS":
        schedule_label = f"평일 {formatted_time}".strip()
    elif raw_repeat == "ONCE":
        schedule_label = f"1회 {formatted_time}".strip()
    else:
        schedule_label = f"매일 {formatted_time}".strip()

    preview = job_preview(turn) if execution_side != "DEVICE" else ""
    details = [
        {"label": "일정", "value": schedule_label},
        {"label": "실행 위치", "value": "기기(앱)" if execution_side == "DEVICE" else "서버"},
        {"label": "확인할 것", "value": describe_steps(recipe)},
        {"label": "알림 조건", "value": describe_condition(recipe.condition)},
    ]
    if preview:
        details.append({"label": "지금 결과", "value": preview})
    summary = (
        f"{recipe.goal} — 앱이 주기적으로 단말기에서 확인하고 조건이 맞을 때만 알려 드려요."
        if execution_side == "DEVICE"
        else f"{recipe.goal} — 정해진 일정마다 서버가 확인하고 조건이 맞을 때만 알려 드려요."
    )
    attach_confirmation_interrupt(
        task, outcome, tool_call_id, tool.name, tool.name, bound,
        title="예약·감시 작업 만들기",
        summary=summary,
        details=details,
        direct=True,
    )
